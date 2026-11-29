"""/menu: navegación del contenido. [Agente Orquestador — Ciclo 1]

Flujo: unidad -> tema -> cápsula -> contenido. Al pulsar "Hacer el quiz" el
control pasa al Agente de Evaluación (app/agents/assessment/quiz.py), que lo
devuelve aquí al terminar mediante el botón Menú.

Solo se muestra lo que el docente dejó activo en el panel.
"""

from datetime import datetime, timezone
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import ( CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardRemove, )
from sqlalchemy import func, select
from app.config import settings

from app.agents.base import (
    estudiante_por_telegram as _estudiante, limpiar_seccion,
    recordar_seccion, teclado_principal, traza, limpiar_estado, enviar_menu_fijo,
    encuesta_disponible, mensaje_encuesta, encuesta_respondida, capsulas_completadas,
)
from app.db.base import SessionLocal
from app.db.models import Capsule, Event, Question, StudySession, Topic

router = Router(name="menu")

UNIDADES = {
    1: "Conceptos básicos",
    2: "Estructuras de programación",
    3: "Vectores y matrices",
    4: "Programación modular",
}


async def _menu_unidades(s) -> tuple[str, InlineKeyboardMarkup]:
    """Solo unidades que tengan al menos un tema activo."""
    filas = await s.execute(
        select(Topic.unidad, func.count(Topic.id))
        .where(Topic.activo.is_(True), Topic.unidad.is_not(None))
        .group_by(Topic.unidad)
    )
    conteo = {u: n for u, n in filas.all()}

    botones = [
        [InlineKeyboardButton(
            text=f"{n}. {nombre}  ({conteo[n]})", callback_data=f"m:u:{n}")]
        for n, nombre in UNIDADES.items() if conteo.get(n)
    ]

    if not botones:
        return ("Todavía no hay contenido disponible. Vuelve pronto.",
                InlineKeyboardMarkup(inline_keyboard=[]))

    return ("📚 <b>Fundamentos de Programación</b>\n\nElige una unidad:",
            InlineKeyboardMarkup(inline_keyboard=botones))


@router.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext):
    await limpiar_estado(state)
    async with SessionLocal() as s:
        est = await _estudiante(s, message.from_user.id)
        if est is None or not est.consentimiento:
            await message.answer("Primero necesito tu registro. Escribe /start.")
            return
        if not est.activo:
            await message.answer("Te retiraste del estudio. Escribe /start para volver.")
            return
        texto, teclado = await _menu_unidades(s)
        enviado = await message.answer(texto, reply_markup=teclado)
    await recordar_seccion(enviado, state)


@router.callback_query(F.data == "m:inicio")
async def cb_inicio(call: CallbackQuery, state: FSMContext):
    await limpiar_estado(state)
    async with SessionLocal() as s:
        texto, teclado = await _menu_unidades(s)

    # Si el quiz terminó en una pregunta con imagen, el mensaje es una foto:
    # no se puede convertir en texto, hay que reemplazarlo.
    if call.message.photo:
        await call.message.delete()
        enviado = await call.message.answer(texto, reply_markup=teclado)
    else:
        enviado = await call.message.edit_text(texto, reply_markup=teclado)

    await recordar_seccion(enviado, state)
    await call.answer()


@router.callback_query(F.data.startswith("m:u:"))
async def cb_unidad(call: CallbackQuery):
    numero = int(call.data.split(":")[2])

    async with SessionLocal() as s:
        temas = list(await s.scalars(
            select(Topic)
            .where(Topic.activo.is_(True), Topic.unidad == numero)
            .order_by(Topic.orden)
        ))

    botones = [
        [InlineKeyboardButton(text=f"{t.emoji or '•'} {t.nombre}",
                              callback_data=f"m:t:{t.id}")]
        for t in temas
    ]
    botones.append([InlineKeyboardButton(text="⬅️ Volver", callback_data="m:inicio")])

    await call.message.edit_text(
        f"<b>Unidad {numero} · {UNIDADES[numero]}</b>\n\nElige un tema:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=botones),
    )
    await call.answer()


@router.callback_query(F.data.startswith("m:t:"))
async def cb_tema(call: CallbackQuery):
    topic_id = call.data.split(":", 2)[2]

    async with SessionLocal() as s:
        tema = await s.get(Topic, topic_id)
        capsulas = list(await s.scalars(
            select(Capsule)
            .where(Capsule.topic_id == topic_id, Capsule.activo.is_(True))
            .order_by(Capsule.orden)
        ))

    if not capsulas:
        await call.answer("Este tema todavía no tiene contenido.", show_alert=True)
        return

    botones = [
        [InlineKeyboardButton(text=f"{c.orden}. {c.titulo}  ·  {c.duracion_min} min",
                              callback_data=f"m:c:{c.id}")]
        for c in capsulas
    ]
    botones.append([InlineKeyboardButton(
        text="⬅️ Unidad", callback_data=f"m:u:{tema.unidad}")])

    await call.message.edit_text(
        f"{tema.emoji or ''} <b>{escape(tema.nombre)}</b>\n\nElige una micro-cápsula:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=botones),
    )
    await call.answer()


@router.callback_query(F.data.startswith("m:c:"))
async def cb_capsula(call: CallbackQuery, state: FSMContext):
    capsule_id = call.data.split(":", 2)[2]

    # Se oculta el menú fijo mientras dura la cápsula: si el estudiante sale a
    # otra pantalla a mitad del quiz, ese tiempo se contaría como tiempo de
    # respuesta y distorsionaría tiempo_seg y duracion_seg.
    aviso = await call.message.answer("⏳", reply_markup=ReplyKeyboardRemove())
    await aviso.delete()

    async with SessionLocal() as s:
        est = await _estudiante(s, call.from_user.id)
        capsula = await s.get(Capsule, capsule_id)
        if est is None or capsula is None:
            await call.answer("No disponible.", show_alert=True)
            return

        async with traza(s, "orchestrator", "abrir_capsula",
                         student_id=est.id,
                         entrada={"capsule_id": capsule_id}) as t:
            # Reutiliza la sesión abierta si vuelve a la misma cápsula sin
            # terminarla: si no, cada reapertura inflaría el denominador de la
            # tasa de finalización.
            sesion = await s.scalar(
                select(StudySession).where(
                    StudySession.student_id == est.id,
                    StudySession.capsule_id == capsule_id,
                    StudySession.finalizada_en.is_(None),
                ).order_by(StudySession.iniciada_en.desc())
            )

            reutilizada = sesion is not None
            if sesion is None:
                sesion = StudySession(
                    student_id=est.id, capsule_id=capsule_id,
                    ciclo=1, estrategia="fija", completada=False,
                )
                s.add(sesion)
                await s.flush()

            s.add(Event(student_id=est.id, session_id=sesion.id, ciclo=1,
                        tipo="capsula_abierta",
                        payload={"capsule_id": capsule_id}))

            t["salida"] = {"session_id": sesion.id, "reutilizada": reutilizada}

        await s.commit()

        session_id = sesion.id
        n_preguntas = await s.scalar(
            select(func.count(Question.id)).where(
                Question.capsule_id == capsule_id, Question.activo.is_(True))
        )
        texto = (f"📖 <b>{escape(capsula.titulo)}</b>\n\n{capsula.contenido}\n\n"
                 f"<i>🎯 {escape(capsula.objetivo)}</i>")

    await state.update_data(session_id=session_id, capsule_id=capsule_id,
                            topic_id=capsula.topic_id, nav_msg_id=None)

    # El callback "m:quiz" lo atiende el Agente de Evaluación.
    if n_preguntas:
        teclado = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"✏️ Hacer el quiz ({n_preguntas})",
                                  callback_data="m:quiz")],
            [InlineKeyboardButton(text="⬅️ Volver",
                                  callback_data="m:salir_capsula")],
        ])
    else:
        teclado = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⬅️ Volver",
                                 callback_data="m:salir_capsula")
        ]])
        texto += "\n\n<i>Esta cápsula aún no tiene preguntas.</i>"

    if call.message.photo:
        await call.message.delete()
        await call.message.answer(texto, reply_markup=teclado)
    else:
        await call.message.edit_text(texto, reply_markup=teclado)
    await call.answer()


@router.message(F.text.startswith("📚 Estudiar"))
async def btn_estudiar(message: Message, state: FSMContext):
    """El menú fijo llega como texto, no como callback: Telegram envía la
    etiqueta del botón como si el estudiante la hubiera escrito."""
    await limpiar_seccion(message, state)
    await cmd_menu(message, state)


@router.message(F.text.startswith("📝 Encuesta"))
async def btn_encuesta(message: Message, state: FSMContext):
    """Acceso permanente a la encuesta desde el menú fijo.

    Se comporta como una sección más: al entrar retira la pantalla anterior,
    así pulsar el botón dos veces no deja dos mensajes idénticos apilados con
    sus botones todavía activos.
    """
    async with SessionLocal() as s:
        est = await _estudiante(s, message.from_user.id)
        if est is None:
            return

        respondida = await encuesta_respondida(s, est.id)
        hechas = await capsulas_completadas(s, est.id)
        codigo = est.codigo_anonimo
        teclado_fijo = await teclado_principal(s, est.id) if respondida else None

    await limpiar_seccion(message, state)

    if respondida:
        # El teclado fijo viaja con este mensaje, así que no se registra como
        # sección: borrarlo después se llevaría el menú por delante.
        await enviar_menu_fijo(
            message,
            "✅ Ya respondiste la encuesta.\n\n¡Muchas gracias por tu ayuda!",
            teclado_fijo, state)
        return

    faltan = settings.ENCUESTA_MIN_CAPSULAS - hechas
    if faltan > 0:
        enviado = await message.answer(
            f"Llevas <b>{hechas}</b> de {settings.ENCUESTA_MIN_CAPSULAS} cápsulas "
            f"<b>distintas</b> completadas. Te "
            f"{'falta' if faltan == 1 else 'faltan'} <b>{faltan}</b> para poder "
            "responder la encuesta.\n\n"
            "<i>Repetir una cápsula que ya hiciste no suma, y hay que terminar "
            "el quiz entero.</i>\n\n"
            "Pulsa 📚 Estudiar para continuar.")
    else:
        texto, teclado = mensaje_encuesta(codigo)
        enviado = await message.answer(texto, reply_markup=teclado)

    await recordar_seccion(enviado, state)


@router.callback_query(F.data == "m:encuesta_ok")
async def cb_encuesta_ok(call: CallbackQuery, state: FSMContext):
    """Marca la encuesta como respondida y retira el botón del teclado fijo."""
    async with SessionLocal() as s:
        est = await _estudiante(s, call.from_user.id)
        if est is None:
            await call.answer()
            return
        if not await encuesta_respondida(s, est.id):
            s.add(Event(student_id=est.id, ciclo=1,
                        tipo="encuesta_respondida", payload={}))
            await s.commit()
        teclado_fijo = await teclado_principal(s, est.id)

    try:
        await call.message.edit_text(
            "✅ <b>Encuesta registrada</b>\n\n"
            "Muchas gracias por tu tiempo. Tus respuestas ayudan a mejorar "
            "el tutor.")
    except Exception:                                # noqa: BLE001
        pass

    await enviar_menu_fijo(call.message, "Tu menú está actualizado 👇",
                           teclado_fijo, state)
    await call.answer()


@router.callback_query(F.data == "m:salir_capsula")
async def cb_salir_capsula(call: CallbackQuery, state: FSMContext):
    """Salida limpia desde el contenido, antes de empezar el quiz.

    Sin esto la única vía es cerrar Telegram, y la sesión queda abierta hasta
    que el cierre por inactividad la recoge sin poder saber cuánto tiempo
    estuvo leyendo. Aquí sí se conoce.
    """
    datos = await state.get_data()
    session_id = datos.get("session_id")

    async with SessionLocal() as s:
        if session_id is not None:
            sesion = await s.get(StudySession, session_id)
            if sesion is not None and sesion.finalizada_en is None:
                ahora = datetime.now(timezone.utc)
                sesion.finalizada_en = ahora
                sesion.duracion_seg = max(
                    0.0, (ahora - sesion.iniciada_en).total_seconds())
                sesion.completada = False
                s.add(Event(student_id=sesion.student_id, session_id=sesion.id,
                            ciclo=1, tipo="capsula_cerrada_por_estudiante",
                            payload={"capsule_id": sesion.capsule_id,
                                     "duracion_seg": round(sesion.duracion_seg, 1)}))
                await s.commit()

        est = await _estudiante(s, call.from_user.id)
        teclado_fijo = await teclado_principal(s, est.id) if est else None

    await limpiar_estado(state)

    # Al salir no se deja ningún menú inline: si quedara uno, viviría por encima
    # del aviso y el estudiante podría abrir una unidad desde una pantalla que ya
    # no corresponde. La navegación vuelve al menú fijo de abajo.
    try:
        await call.message.delete()
    except Exception:                                # noqa: BLE001
        pass
    await state.update_data(nav_msg_id=None)

    if teclado_fijo is not None:
        await enviar_menu_fijo(
            call.message,
            "Sin problema. Puedes retomar esta cápsula cuando te vaya mejor.\n"
            "Pulsa 📚 Estudiar cuando quieras continuar.",
            teclado_fijo, state)

    await call.answer()