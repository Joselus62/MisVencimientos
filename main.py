import calendar
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from correo_sync import buscar_ultimo_vencimiento_por_remitente

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "vencimientos.db"
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)

app = FastAPI(title="Control de Vencimientos · eiyde", version="2.2.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------
# Base de datos SQLite
# ---------------------------------------------------------
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS obligaciones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tipo TEXT NOT NULL,                 -- 'Servicio' o 'Tarjeta'
                nombre TEXT NOT NULL,               -- Ej: Edemsa, Visa
                banco_entidad TEXT DEFAULT '',      -- Ej: Banco Galicia (para tarjetas)
                fecha_vencimiento TEXT NOT NULL,    -- YYYY-MM-DD
                monto REAL,                         -- Opcional
                correo_remitente TEXT DEFAULT '',   -- Remitente para sincronización automática
                pagado INTEGER NOT NULL DEFAULT 0,  -- 0 = Pendiente, 1 = Pagado
                notas TEXT DEFAULT '',
                creado_en TEXT NOT NULL
            )
            """
        )
        conn.commit()


init_db()


# ---------------------------------------------------------
# Modelos Pydantic
# ---------------------------------------------------------
class ObligacionCreate(BaseModel):
    tipo: str = Field(..., pattern="^(Servicio|Tarjeta)$")
    nombre: str = Field(..., min_length=1, max_length=100)
    banco_entidad: Optional[str] = ""
    fecha_vencimiento: date
    monto: Optional[float] = None
    correo_remitente: Optional[str] = ""
    notas: Optional[str] = ""


# ---------------------------------------------------------
# Utilidades de fechas y alertas
# ---------------------------------------------------------
def calcular_alerta(fecha_str: str, pagado: bool):
    if pagado:
        return {"nivel": "pagado", "etiqueta": "Pagado", "dias_restantes": None}

    hoy = date.today()
    venc = date.fromisoformat(fecha_str)
    dias = (venc - hoy).days

    if dias < 0:
        return {
            "nivel": "vencido",
            "etiqueta": f"Vencido hace {abs(dias)} día(s)",
            "dias_restantes": dias,
        }
    elif dias == 0:
        return {
            "nivel": "hoy",
            "etiqueta": "¡Vence HOY!",
            "dias_restantes": 0,
        }
    elif dias <= 5:
        return {
            "nivel": "proximo",
            "etiqueta": f"Vence en {dias} día(s)",
            "dias_restantes": dias,
        }
    else:
        return {
            "nivel": "ok",
            "etiqueta": f"Faltan {dias} días",
            "dias_restantes": dias,
        }


def sumar_un_mes(fecha_str: str) -> str:
    d = date.fromisoformat(fecha_str)
    mes = d.month + 1
    anio = d.year
    if mes > 12:
        mes = 1
        anio += 1
    ultimo_dia = calendar.monthrange(anio, mes)[1]
    dia = min(d.day, ultimo_dia)
    return date(anio, mes, dia).isoformat()


def serializar_fila(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["pagado"] = bool(item["pagado"])
    item["alerta"] = calcular_alerta(item["fecha_vencimiento"], item["pagado"])
    return item


# ---------------------------------------------------------
# Endpoints API
# ---------------------------------------------------------
@app.get("/api/obligaciones")
def listar_obligaciones():
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM obligaciones ORDER BY pagado ASC, fecha_vencimiento ASC"
        ).fetchall()

    items = [serializar_fila(r) for r in rows]

    resumen = {
        "vencidos": sum(1 for i in items if i["alerta"]["nivel"] == "vencido"),
        "hoy": sum(1 for i in items if i["alerta"]["nivel"] == "hoy"),
        "proximos": sum(1 for i in items if i["alerta"]["nivel"] == "proximo"),
        "pagados": sum(1 for i in items if i["alerta"]["nivel"] == "pagado"),
        "total_pendiente": round(
            sum(i["monto"] or 0 for i in items if not i["pagado"]), 2
        ),
    }

    return {"resumen": resumen, "items": items}


@app.post("/api/obligaciones", status_code=201)
def crear_obligacion(data: ObligacionCreate):
    ahora = datetime.now().isoformat(timespec="seconds")
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO obligaciones
            (tipo, nombre, banco_entidad, fecha_vencimiento, monto, correo_remitente, notas, creado_en)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data.tipo,
                data.nombre.strip(),
                (data.banco_entidad or "").strip(),
                data.fecha_vencimiento.isoformat(),
                data.monto,
                (data.correo_remitente or "").strip(),
                (data.notas or "").strip(),
                ahora,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM obligaciones WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
    return serializar_fila(row)


@app.patch("/api/obligaciones/{item_id}/toggle-pagado")
def toggle_pagado(item_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM obligaciones WHERE id = ?", (item_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Registro no encontrado")
        nuevo_estado = 0 if row["pagado"] else 1
        conn.execute(
            "UPDATE obligaciones SET pagado = ? WHERE id = ?",
            (nuevo_estado, item_id),
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM obligaciones WHERE id = ?", (item_id,)
        ).fetchone()
    return serializar_fila(updated)


@app.post("/api/obligaciones/{item_id}/renovar")
def renovar_mes(item_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM obligaciones WHERE id = ?", (item_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Registro no encontrado")
        nueva_fecha = sumar_un_mes(row["fecha_vencimiento"])
        conn.execute(
            "UPDATE obligaciones SET fecha_vencimiento = ?, pagado = 0 WHERE id = ?",
            (nueva_fecha, item_id),
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM obligaciones WHERE id = ?", (item_id,)
        ).fetchone()
    return serializar_fila(updated)


@app.delete("/api/obligaciones/{item_id}")
def eliminar_obligacion(item_id: int):
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM obligaciones WHERE id = ?", (item_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Registro no encontrado")
    return {"ok": True}


@app.post("/api/sincronizar-correo")
def sincronizar_correo():
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM obligaciones WHERE TRIM(COALESCE(correo_remitente, '')) != ''"
        ).fetchall()

        if not rows:
            return {
                "ok": False,
                "mensaje": "No tenés ningún servicio o tarjeta con 'correo remitente' cargado.",
                "actualizados": 0,
                "detalle": [],
            }

        actualizados = 0
        detalle = []

        for row in rows:
            remitente = row["correo_remitente"].strip()
            fecha_iso, monto, msg = buscar_ultimo_vencimiento_por_remitente(remitente)

            if fecha_iso:
                nuevo_monto = monto if monto is not None else row["monto"]
                es_nueva_fecha = fecha_iso > row["fecha_vencimiento"]
                nuevo_pagado = 0 if es_nueva_fecha else row["pagado"]

                conn.execute(
                    """
                    UPDATE obligaciones
                    SET fecha_vencimiento = ?, monto = ?, pagado = ?
                    WHERE id = ?
                    """,
                    (fecha_iso, nuevo_monto, nuevo_pagado, row["id"]),
                )
                actualizados += 1
                detalle.append(
                    {
                        "nombre": row["nombre"],
                        "estado": "actualizado",
                        "fecha": fecha_iso,
                        "monto": nuevo_monto,
                        "info": msg,
                    }
                )
            else:
                detalle.append(
                    {
                        "nombre": row["nombre"],
                        "estado": "sin_cambios",
                        "info": msg,
                    }
                )

        conn.commit()

    return {
        "ok": True,
        "mensaje": f"Sincronización lista: {actualizados} registro(s) actualizado(s).",
        "actualizados": actualizados,
        "detalle": detalle,
    }


# ---------------------------------------------------------
# Interfaz Web Universal (Identidad eiyde)
# ---------------------------------------------------------
HTML_UI = """<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Control de Vencimientos · eiyde</title>
  <style>
    :root {
      --bg: #f4f5fb;
      --surface: #ffffff;
      --text: #0f172a;
      --muted: #64748b;
      --border: #e2e8f0;
      --brand-purple: #7c3aed;
      --brand-teal: #0d9488;
      --brand-gradient: linear-gradient(135deg, #7c3aed 0%, #2563eb 55%, #14b8a6 100%);
      --danger: #e11d48;
      --danger-bg: #fff1f2;
      --warn: #d97706;
      --warn-bg: #fffbeb;
      --info: #4f46e5;
      --info-bg: #eef2ff;
      --ok: #0f766e;
      --ok-bg: #f0fdfa;
      --shadow-sm: 0 2px 8px rgba(15, 23, 42, 0.04);
      --shadow-md: 0 10px 25px -5px rgba(15, 23, 42, 0.07), 0 4px 10px -4px rgba(15, 23, 42, 0.04);
      --radius: 16px;
    }

    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", sans-serif;
      background:
        radial-gradient(circle at 8% 0%, rgba(124, 58, 237, 0.09), transparent 36%),
        radial-gradient(circle at 92% 6%, rgba(20, 184, 166, 0.10), transparent 34%),
        var(--bg);
      color: var(--text);
      line-height: 1.5;
      min-height: 100vh;
    }

    .topbar {
      background: rgba(255, 255, 255, 0.85);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid rgba(226, 232, 240, 0.85);
    }

    .topbar-inner {
      max-width: 1120px;
      margin: 0 auto;
      padding: 8px 20px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 14px;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 18px;
    }

    .brand-logo {
      height: 200px;
      width: auto;
      object-fit: contain;
      border-radius: 16px;
    }

    .brand-divider {
      width: 1px;
      height: 120px;
      background: var(--border);
    }

    .brand-title h1 {
      margin: 0;
      font-size: 1.35rem;
      font-weight: 700;
      letter-spacing: -0.02em;
    }

    .brand-title p {
      margin: 4px 0 0;
      font-size: 0.88rem;
      color: var(--muted);
    }

    .header-actions {
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
    }

    .container {
      max-width: 1120px;
      margin: 0 auto;
      padding: 26px 20px 64px;
    }

    .alert-banner {
      display: none;
      background: var(--danger-bg);
      border: 1px solid #fecdd3;
      border-left: 5px solid var(--danger);
      color: #9f1239;
      padding: 14px 18px;
      border-radius: 12px;
      margin-bottom: 22px;
      font-weight: 500;
      align-items: center;
      gap: 10px;
      box-shadow: var(--shadow-sm);
    }

    .kpis {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 14px;
      margin-bottom: 24px;
    }

    .kpi {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 18px 20px;
      box-shadow: var(--shadow-sm);
      position: relative;
      overflow: hidden;
    }

    .kpi::before {
      content: "";
      position: absolute;
      top: 0;
      left: 0;
      right: 0;
      height: 3px;
      background: var(--border);
    }

    .kpi.vencido::before { background: var(--danger); }
    .kpi.hoy::before { background: var(--warn); }
    .kpi.proximo::before { background: var(--info); }
    .kpi.pagado::before { background: var(--brand-teal); }
    .kpi.total::before { background: var(--brand-gradient); }

    .kpi .label {
      font-size: 0.76rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
    }

    .kpi .value {
      font-size: 1.75rem;
      font-weight: 800;
      margin-top: 6px;
      letter-spacing: -0.02em;
    }

    .kpi.vencido .value { color: var(--danger); }
    .kpi.hoy .value { color: var(--warn); }
    .kpi.proximo .value { color: var(--info); }
    .kpi.pagado .value { color: var(--ok); }
    .kpi.total .value {
      background: var(--brand-gradient);
      -webkit-background-clip: text;
      -webkit-text-fill-color: transparent;
    }

    .grid-layout {
      display: grid;
      grid-template-columns: 350px 1fr;
      gap: 22px;
      align-items: start;
    }

    @media (max-width: 900px) {
      .grid-layout { grid-template-columns: 1fr; }
      .brand-divider { display: none; }
    }

    .panel {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 22px;
      box-shadow: var(--shadow-md);
    }

    .panel-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
      margin-bottom: 18px;
    }

    .panel h2 {
      margin: 0;
      font-size: 1.08rem;
      font-weight: 700;
      letter-spacing: -0.01em;
    }

    .filters {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
    }

    .filter-pill {
      border: 1px solid var(--border);
      background: #f8fafc;
      color: var(--muted);
      padding: 5px 11px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s ease;
    }

    .filter-pill:hover {
      border-color: #cbd5e1;
      color: var(--text);
    }

    .filter-pill.active {
      background: var(--text);
      color: #fff;
      border-color: var(--text);
    }

    .field {
      margin-bottom: 14px;
    }

    label {
      display: block;
      font-size: 0.82rem;
      font-weight: 600;
      margin-bottom: 5px;
      color: #334155;
    }

    input, select {
      width: 100%;
      padding: 10px 12px;
      border: 1px solid var(--border);
      border-radius: 10px;
      font-size: 0.92rem;
      font-family: inherit;
      background: #f8fafc;
      color: var(--text);
      transition: all 0.15s ease;
    }

    input:focus, select:focus {
      outline: none;
      background: #fff;
      border-color: var(--brand-purple);
      box-shadow: 0 0 0 4px rgba(124, 58, 237, 0.12);
    }

    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      padding: 10px 15px;
      border-radius: 10px;
      border: 1px solid transparent;
      font-size: 0.86rem;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.18s ease;
    }

    .btn svg {
      width: 16px;
      height: 16px;
      flex-shrink: 0;
    }

    .btn-gradient {
      background: var(--brand-gradient);
      color: #fff;
      box-shadow: 0 4px 12px rgba(124, 58, 237, 0.25);
    }
    .btn-gradient:hover {
      transform: translateY(-1px);
      box-shadow: 0 6px 16px rgba(124, 58, 237, 0.34);
    }
    .btn-gradient:disabled {
      opacity: 0.65;
      transform: none;
      cursor: not-allowed;
    }

    .btn-full {
      width: 100%;
      margin-top: 6px;
      padding: 11px 16px;
    }

    .btn-sm {
      padding: 6px 10px;
      font-size: 0.78rem;
      border-radius: 8px;
    }

    .btn-outline {
      background: #fff;
      border-color: var(--border);
      color: var(--text);
    }
    .btn-outline:hover {
      background: #f8fafc;
      border-color: #cbd5e1;
    }

    .btn-success-soft {
      background: var(--ok-bg);
      border-color: #99f6e4;
      color: var(--ok);
    }
    .btn-success-soft:hover { background: #ccfbf1; }

    .btn-danger-outline {
      background: #fff;
      border-color: #fecdd3;
      color: var(--danger);
    }
    .btn-danger-outline:hover { background: var(--danger-bg); }

    .list {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }

    .item-card {
      border: 1px solid var(--border);
      border-left: 4px solid #94a3b8;
      border-radius: 12px;
      padding: 15px 16px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 14px;
      flex-wrap: wrap;
      background: #fff;
      transition: transform 0.15s ease, box-shadow 0.15s ease;
    }

    .item-card:hover {
      transform: translateY(-1px);
      box-shadow: var(--shadow-sm);
    }

    .item-card.estado-vencido { border-left-color: var(--danger); }
    .item-card.estado-hoy { border-left-color: var(--warn); }
    .item-card.estado-proximo { border-left-color: var(--info); }
    .item-card.estado-pagado {
      border-left-color: var(--brand-teal);
      opacity: 0.72;
      background: #f8fafc;
    }

    .item-title {
      font-weight: 700;
      font-size: 1.02rem;
      color: var(--text);
    }

    .item-meta {
      font-size: 0.85rem;
      color: var(--muted);
      margin-top: 3px;
    }

    .badges {
      display: flex;
      gap: 6px;
      align-items: center;
      margin-top: 8px;
      flex-wrap: wrap;
    }

    .badge {
      font-size: 0.73rem;
      font-weight: 700;
      padding: 3px 9px;
      border-radius: 999px;
    }

    .badge-tipo { background: #f1f5f9; color: #334155; }
    .badge-vencido { background: var(--danger-bg); color: var(--danger); }
    .badge-hoy { background: var(--warn-bg); color: var(--warn); }
    .badge-proximo { background: var(--info-bg); color: var(--info); }
    .badge-ok { background: #f1f5f9; color: #475569; }
    .badge-pagado { background: var(--ok-bg); color: var(--ok); }

    .item-actions {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
    }

    .empty {
      text-align: center;
      padding: 42px 20px;
      color: var(--muted);
      font-size: 0.92rem;
      background: #f8fafc;
      border: 1px dashed #cbd5e1;
      border-radius: 12px;
    }

    .toast {
      position: fixed;
      right: 20px;
      bottom: 20px;
      background: var(--text);
      color: #fff;
      padding: 13px 18px;
      border-radius: 12px;
      font-size: 0.88rem;
      font-weight: 500;
      box-shadow: 0 12px 30px rgba(15, 23, 42, 0.28);
      transform: translateY(100px);
      opacity: 0;
      transition: all 0.25s ease;
      z-index: 100;
      max-width: 380px;
      white-space: pre-line;
    }

    .toast.show {
      transform: translateY(0);
      opacity: 1;
    }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand">
        <img src="/static/logo.png" alt="eiyde Software & Web Development" class="brand-logo" onerror="this.style.display='none'" />
        <div class="brand-divider"></div>
        <div class="brand-title">
          <h1>Control de Vencimientos</h1>
          <p>Servicios, tarjetas y alertas automáticas</p>
        </div>
      </div>

      <div class="header-actions">
        <button class="btn btn-gradient" id="btnSync" onclick="sincronizarCorreo()">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/></svg>
          Sincronizar correo
        </button>
        <button class="btn btn-outline" onclick="activarNotificaciones()">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>
          Activar notificaciones
        </button>
      </div>
    </div>
  </header>

  <main class="container">
    <div id="alertBanner" class="alert-banner"></div>

    <section class="kpis">
      <div class="kpi vencido">
        <div class="label">Vencidos</div>
        <div class="value" id="kpiVencidos">0</div>
      </div>
      <div class="kpi hoy">
        <div class="label">Vencen hoy</div>
        <div class="value" id="kpiHoy">0</div>
      </div>
      <div class="kpi proximo">
        <div class="label">Próximos 5 días</div>
        <div class="value" id="kpiProximos">0</div>
      </div>
      <div class="kpi pagado">
        <div class="label">Pagados</div>
        <div class="value" id="kpiPagados">0</div>
      </div>
      <div class="kpi total">
        <div class="label">Total pendiente</div>
        <div class="value" id="kpiTotal">$0</div>
      </div>
    </section>

    <div class="grid-layout">
      <section class="panel">
        <h2 style="margin-bottom: 16px;">Nuevo servicio o tarjeta</h2>
        <form id="formObligacion">
          <div class="field">
            <label for="tipo">Tipo</label>
            <select id="tipo" required>
              <option value="Servicio">Servicio (Luz, Gas, Agua, Internet...)</option>
              <option value="Tarjeta">Tarjeta de crédito</option>
            </select>
          </div>
          <div class="field">
            <label for="nombre">Empresa o Tarjeta</label>
            <input id="nombre" placeholder="Ej: Edemsa o Visa" required />
          </div>
          <div class="field">
            <label for="banco_entidad">Banco / Entidad (ideal para tarjetas)</label>
            <input id="banco_entidad" placeholder="Ej: Banco Galicia / Banco Nación" />
          </div>
          <div class="field">
            <label for="fecha_vencimiento">Fecha de vencimiento</label>
            <input id="fecha_vencimiento" type="date" required />
          </div>
          <div class="field">
            <label for="monto">Monto estimado (opcional)</label>
            <input id="monto" type="number" step="0.01" min="0" placeholder="Ej: 45200.50" />
          </div>
          <div class="field">
            <label for="correo_remitente">Correo remitente (sincronización automática)</label>
            <input id="correo_remitente" placeholder="Ej: avisos@edemsa.com" />
          </div>
          <button type="submit" class="btn btn-gradient btn-full">
            Guardar vencimiento
          </button>
        </form>
      </section>

      <section class="panel">
        <div class="panel-header">
          <h2>Próximos vencimientos</h2>
          <div class="filters">
            <button class="filter-pill active" data-filter="todos" onclick="cambiarFiltro('todos', this)">Todos</button>
            <button class="filter-pill" data-filter="pendientes" onclick="cambiarFiltro('pendientes', this)">Pendientes</button>
            <button class="filter-pill" data-filter="urgentes" onclick="cambiarFiltro('urgentes', this)">Hoy / Vencidos</button>
            <button class="filter-pill" data-filter="pagados" onclick="cambiarFiltro('pagados', this)">Pagados</button>
          </div>
        </div>
        <div id="lista" class="list">
          <div class="empty">Cargando vencimientos...</div>
        </div>
      </section>
    </div>
  </main>

  <div id="toast" class="toast"></div>

  <script>
    let itemsCache = [];
    let filtroActual = 'todos';

    const fmtMoney = (n) => {
      if (n === null || n === undefined || Number.isNaN(n)) return '';
      return new Intl.NumberFormat('es-AR', { style: 'currency', currency: 'ARS', maximumFractionDigits: 0 }).format(n);
    };

    const fmtDate = (iso) => {
      const [y, m, d] = iso.split('-');
      return `${d}/${m}/${y}`;
    };

    function mostrarToast(texto, ms = 3600) {
      const t = document.getElementById('toast');
      t.textContent = texto;
      t.classList.add('show');
      clearTimeout(window._toastTimer);
      window._toastTimer = setTimeout(() => t.classList.remove('show'), ms);
    }

    function cambiarFiltro(filtro, btn) {
      filtroActual = filtro;
      document.querySelectorAll('.filter-pill').forEach(p => p.classList.remove('active'));
      btn.classList.add('active');
      renderLista();
    }

    function renderLista() {
      const lista = document.getElementById('lista');
      let filtrados = itemsCache;

      if (filtroActual === 'pendientes') {
        filtrados = itemsCache.filter(i => !i.pagado);
      } else if (filtroActual === 'urgentes') {
        filtrados = itemsCache.filter(i => i.alerta.nivel === 'vencido' || i.alerta.nivel === 'hoy');
      } else if (filtroActual === 'pagados') {
        filtrados = itemsCache.filter(i => i.pagado);
      }

      if (filtrados.length === 0) {
        lista.innerHTML = '<div class="empty">No hay vencimientos para mostrar en esta vista.</div>';
        return;
      }

      lista.innerHTML = filtrados.map(item => {
        const bancoTxt = item.banco_entidad ? ` · ${item.banco_entidad}` : '';
        const montoTxt = item.monto ? ` · <strong>${fmtMoney(item.monto)}</strong>` : '';
        const correoTxt = item.correo_remitente ? `<div class="item-meta">Remitente correo: ${item.correo_remitente}</div>` : '';
        const badgeClass = `badge-${item.alerta.nivel}`;

        return `
          <div class="item-card estado-${item.alerta.nivel}">
            <div>
              <div class="item-title">${item.nombre}${bancoTxt}</div>
              <div class="item-meta">Vence: <strong>${fmtDate(item.fecha_vencimiento)}</strong>${montoTxt}</div>
              ${correoTxt}
              <div class="badges">
                <span class="badge badge-tipo">${item.tipo}</span>
                <span class="badge ${badgeClass}">${item.alerta.etiqueta}</span>
              </div>
            </div>
            <div class="item-actions">
              <button class="btn btn-sm ${item.pagado ? 'btn-outline' : 'btn-success-soft'}" onclick="togglePagado(${item.id})">
                ${item.pagado ? 'Marcar pendiente' : 'Marcar pagado'}
              </button>
              <button class="btn btn-sm btn-outline" onclick="renovarMes(${item.id})" title="Avanza la fecha al próximo mes">
                +1 mes
              </button>
              <button class="btn btn-sm btn-danger-outline" onclick="eliminarItem(${item.id})">
                Eliminar
              </button>
            </div>
          </div>
        `;
      }).join('');
    }

    async function cargarDatos() {
      const res = await fetch('/api/obligaciones');
      const data = await res.json();
      const { resumen, items } = data;
      itemsCache = items;

      document.getElementById('kpiVencidos').textContent = resumen.vencidos;
      document.getElementById('kpiHoy').textContent = resumen.hoy;
      document.getElementById('kpiProximos').textContent = resumen.proximos;
      document.getElementById('kpiPagados').textContent = resumen.pagados;
      document.getElementById('kpiTotal').textContent = fmtMoney(resumen.total_pendiente) || '$0';

      const banner = document.getElementById('alertBanner');
      if (resumen.vencidos > 0 || resumen.hoy > 0) {
        const partes = [];
        if (resumen.hoy > 0) partes.push(`${resumen.hoy} vencimiento(s) HOY`);
        if (resumen.vencidos > 0) partes.push(`${resumen.vencidos} vencido(s)`);
        banner.style.display = 'flex';
        banner.textContent = `Atención: tenés ${partes.join(' y ')}. Revisá la lista abajo.`;
        notificarSiCorresponde(banner.textContent);
      } else {
        banner.style.display = 'none';
      }

      renderLista();
    }

    document.getElementById('formObligacion').addEventListener('submit', async (e) => {
      e.preventDefault();
      const montoVal = document.getElementById('monto').value;
      const payload = {
        tipo: document.getElementById('tipo').value,
        nombre: document.getElementById('nombre').value,
        banco_entidad: document.getElementById('banco_entidad').value,
        fecha_vencimiento: document.getElementById('fecha_vencimiento').value,
        monto: montoVal ? parseFloat(montoVal) : null,
        correo_remitente: document.getElementById('correo_remitente').value
      };

      const res = await fetch('/api/obligaciones', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });

      if (res.ok) {
        e.target.reset();
        mostrarToast('Vencimiento guardado correctamente.');
        cargarDatos();
      } else {
        mostrarToast('Revisá los datos ingresados.');
      }
    });

    async function togglePagado(id) {
      await fetch(`/api/obligaciones/${id}/toggle-pagado`, { method: 'PATCH' });
      mostrarToast('Estado actualizado.');
      cargarDatos();
    }

    async function renovarMes(id) {
      await fetch(`/api/obligaciones/${id}/renovar`, { method: 'POST' });
      mostrarToast('Fecha avanzada al próximo mes.');
      cargarDatos();
    }

    async function eliminarItem(id) {
      if (!confirm('¿Eliminar este registro?')) return;
      await fetch(`/api/obligaciones/${id}`, { method: 'DELETE' });
      mostrarToast('Registro eliminado.');
      cargarDatos();
    }

    async function sincronizarCorreo() {
      const btn = document.getElementById('btnSync');
      const htmlOriginal = btn.innerHTML;
      btn.disabled = true;
      btn.textContent = 'Buscando en el correo...';

      try {
        const res = await fetch('/api/sincronizar-correo', { method: 'POST' });
        const data = await res.json();
        mostrarToast(data.mensaje, 5000);
        cargarDatos();
      } catch (err) {
        mostrarToast('Error al conectar con el servidor para sincronizar el correo.');
      } finally {
        btn.disabled = false;
        btn.innerHTML = htmlOriginal;
      }
    }

    function activarNotificaciones() {
      if (!("Notification" in window)) {
        mostrarToast("Tu navegador no soporta notificaciones de escritorio.");
        return;
      }
      Notification.requestPermission().then(p => {
        if (p === 'granted') {
          new Notification("Alertas activadas · eiyde", { body: "Te avisaremos cuando tengas vencimientos hoy o atrasados." });
          mostrarToast("Notificaciones activadas.");
        } else {
          mostrarToast("Permiso de notificaciones denegado.");
        }
      });
    }

    function notificarSiCorresponde(texto) {
      if ("Notification" in window && Notification.permission === "granted" && !window._notificadoHoy) {
        new Notification("Control de Vencimientos · eiyde", { body: texto });
        window._notificadoHoy = true;
      }
    }

    cargarDatos();
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def home():
    return HTML_UI