#!/usr/bin/env python3
"""
Popula o BikeTracker com dados sintéticos ricos e realistas via API REST + PostGIS/MinIO.

Foco em 2 atletas com perfis distintos e ~60 rotas ao todo (32 + 28), cobrindo:
- 6 arquétipos geométricos e altimétricos (circuitos fechados, subidas em zigue-zague/switchbacks,
  ida-e-volta costeira, travessias ponto-a-ponto, gravel ondulado e circuito plano de TT)
- Distâncias de 7 km (commute/sprint) a 158 km (Audax/Gran Fondo)
- Altimetrias de 18 m (plano) a 2.850 m (Hors Catégorie)
- Dificuldades FACIL, MODERADA e DIFICIL
- Rotas públicas (com preview PNG no MinIO) e privadas
- Rotas nos últimos 7 dias (gráfico semanal preenchido) + histórico de 90 dias
- Cidades no Brasil (SP, RJ, Campos do Jordão, Florianópolis, BH, Ubatuba, Bento Gonçalves, Santos, Campinas)
  e rotas internacionais (PT, ES, FR, IT, CO, CL, AR, NL, CH)
- Metas em todas as unidades (km, metros, rides, horas) e estados (100% concluída, em progresso, expirada)
- Fotos sintéticas PNG anexadas às atividades no MinIO + comentários cruzados entre os atletas
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import random
import ssl
import struct
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
import zlib
from datetime import date, datetime, timedelta, timezone
from typing import Any


# ---------------------------------------------------------------------------
# Cliente HTTP simples (suporta HTTPS self-signed do Traefik/Nginx local)
# ---------------------------------------------------------------------------

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def api_request(
    base_url: str,
    method: str,
    path: str,
    payload: Any = None,
    token: str | None = None,
    raw_body: bytes | None = None,
    content_type: str = "application/json",
) -> Any:
    url = f"{base_url.rstrip('/')}{path}"
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    data: bytes | None = None
    if raw_body is not None:
        data = raw_body
        headers["Content-Type"] = content_type
    elif payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=30) as resp:
            body = resp.read()
            if not body:
                return None
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype or body.startswith((b"{", b"[")):
                return json.loads(body.decode("utf-8"))
            return body.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} em {method} {path}: {err_body}") from exc


def upload_multipart_images(
    base_url: str,
    route_id: str,
    images: list[tuple[str, bytes]],
    token: str,
) -> Any:
    boundary = f"----BikeTrackerSeed{uuid.uuid4().hex}"
    buf = io.BytesIO()
    for filename, png_bytes in images:
        buf.write(f"--{boundary}\r\n".encode())
        buf.write(
            f'Content-Disposition: form-data; name="files"; filename="{filename}"\r\n'.encode()
        )
        buf.write(b"Content-Type: image/png\r\n\r\n")
        buf.write(png_bytes)
        buf.write(b"\r\n")
    buf.write(f"--{boundary}--\r\n".encode())

    return api_request(
        base_url,
        "POST",
        f"/api/activities/{route_id}/images",
        token=token,
        raw_body=buf.getvalue(),
        content_type=f"multipart/form-data; boundary={boundary}",
    )


# ---------------------------------------------------------------------------
# Utilitários Kubernetes / PostgreSQL (para ajuste de role ADMIN e datas de metas)
# ---------------------------------------------------------------------------


def find_primary_db_pod(namespace: str = "biketracker") -> str | None:
    try:
        out = subprocess.check_output(
            [
                "kubectl",
                "get",
                "pods",
                "-n",
                namespace,
                "-l",
                "cnpg.io/instanceRole=primary",
                "-o",
                "jsonpath={.items[0].metadata.name}",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out or None
    except Exception:
        return None


def run_psql(sql: str, namespace: str = "biketracker") -> bool:
    pod = find_primary_db_pod(namespace)
    if not pod:
        return False
    try:
        subprocess.run(
            [
                "kubectl",
                "exec",
                "-n",
                namespace,
                pod,
                "-c",
                "postgres",
                "--",
                "psql",
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-c",
                sql,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Gerador de imagens PNG sintéticas (paisagens minimalistas de ciclismo)
# ---------------------------------------------------------------------------

THEMES = {
    "sunset_serra": {
        "sky_top": (28, 37, 89),
        "sky_bot": (244, 132, 74),
        "sun": (255, 214, 112),
        "mtn1": (68, 56, 102),
        "mtn2": (36, 33, 64),
        "road": (55, 58, 70),
    },
    "coastal_blue": {
        "sky_top": (24, 116, 205),
        "sky_bot": (178, 235, 242),
        "sun": (255, 245, 180),
        "mtn1": (38, 166, 154),
        "mtn2": (21, 101, 130),
        "road": (69, 90, 100),
    },
    "alpine_dawn": {
        "sky_top": (38, 50, 72),
        "sky_bot": (219, 168, 172),
        "sun": (255, 230, 195),
        "mtn1": (96, 112, 138),
        "mtn2": (45, 58, 78),
        "road": (62, 68, 76),
    },
    "forest_gravel": {
        "sky_top": (75, 139, 190),
        "sky_bot": (215, 238, 212),
        "sun": (255, 244, 179),
        "mtn1": (67, 124, 82),
        "mtn2": (35, 77, 50),
        "road": (141, 110, 83),
    },
}


def generate_landscape_png(theme_name: str, seed_val: int, width: int = 480, height: int = 300) -> bytes:
    rng = random.Random(seed_val)
    t = THEMES[theme_name]
    sun_x = int(width * rng.uniform(0.25, 0.78))
    sun_y = int(height * rng.uniform(0.20, 0.38))
    sun_r = int(height * 0.11)

    p1 = rng.uniform(0, 6.28)
    p2 = rng.uniform(0, 6.28)

    mtn1_y = [
        int(
            height
            * (
                0.54
                + 0.09 * math.sin(x * 0.015 + p1)
                + 0.05 * math.cos(x * 0.037 + p2)
            )
        )
        for x in range(width)
    ]
    mtn2_y = [
        int(
            height
            * (
                0.68
                + 0.07 * math.sin(x * 0.021 + p2)
                + 0.03 * math.cos(x * 0.051 + p1)
            )
        )
        for x in range(width)
    ]

    vanish_x = int(width * rng.uniform(0.40, 0.60))
    horizon_y = int(height * 0.73)

    rows = bytearray()
    sun_r2 = sun_r * sun_r
    for y in range(height):
        rows.append(0)  # filtro PNG None
        fy = y / max(height - 1, 1)
        sr = int(t["sky_top"][0] * (1 - fy) + t["sky_bot"][0] * fy)
        sg = int(t["sky_top"][1] * (1 - fy) + t["sky_bot"][1] * fy)
        sb = int(t["sky_top"][2] * (1 - fy) + t["sky_bot"][2] * fy)

        dy2 = (y - sun_y) * (y - sun_y)
        in_road_band = y >= horizon_y
        road_half_w = 0
        road_center = vanish_x
        if in_road_band:
            rf = (y - horizon_y) / max(height - horizon_y, 1)
            road_half_w = int(4 + rf * (width * 0.24))
            road_center = int(vanish_x + math.sin(rf * 3.1) * 28 * (1 - rf))

        for x in range(width):
            if in_road_band and abs(x - road_center) <= road_half_w:
                if abs(x - road_center) <= 1 and (y // 10) % 2 == 0:
                    r, g, b = (245, 224, 120)
                else:
                    r, g, b = t["road"]
            elif y >= mtn2_y[x]:
                r, g, b = t["mtn2"]
            elif y >= mtn1_y[x]:
                r, g, b = t["mtn1"]
            elif (x - sun_x) * (x - sun_x) + dy2 <= sun_r2:
                r, g, b = t["sun"]
            else:
                r, g, b = sr, sg, sb
            rows.extend((r, g, b))

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


# ---------------------------------------------------------------------------
# Gerador geométrico e altimétrico 4D (lon, lat, alt, timestamp)
# ---------------------------------------------------------------------------


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def rotate_xy(x: float, y: float, bearing_deg: float) -> tuple[float, float]:
    rad = math.radians(bearing_deg)
    c, s = math.cos(rad), math.sin(rad)
    return x * c - y * s, x * s + y * c


def generate_raw_shape(
    archetype: str, n_points: int, rng: random.Random, bearing_deg: float
) -> list[tuple[float, float]]:
    """Retorna deslocamentos (east_km, north_km) em escala unitária antes da normalização."""
    p1 = rng.uniform(0, math.tau)
    p2 = rng.uniform(0, math.tau)
    pts: list[tuple[float, float]] = []

    if archetype == "loop":
        for i in range(n_points):
            t = i / (n_points - 1)
            ang = t * math.tau
            rad = (
                1.0
                + 0.20 * math.sin(2 * ang + p1)
                + 0.11 * math.cos(3 * ang + p2)
                + 0.05 * math.sin(5 * ang)
            )
            # Ancora início em (0, 0)
            x = rad * math.cos(ang) - (1.0 + 0.20 * math.sin(p1) + 0.11 * math.cos(p2))
            y = rad * (0.78 * math.sin(ang))
            pts.append(rotate_xy(x, y, bearing_deg))

    elif archetype == "switchbacks":
        n_turns = rng.randint(6, 11)
        for i in range(n_points):
            t = i / (n_points - 1)
            forward = t * 2.2
            lateral = 0.28 * math.sin(n_turns * math.pi * t) * (0.55 + 0.45 * math.sin(math.pi * t))
            drift = 0.15 * math.sin(2.0 * math.pi * t + p1)
            pts.append(rotate_xy(forward, lateral + drift, bearing_deg))

    elif archetype == "out_and_back":
        for i in range(n_points):
            t = i / (n_points - 1)
            u = 1.0 - abs(2.0 * t - 1.0)  # 0 -> 1 -> 0
            forward = u * 2.5
            curve = 0.24 * math.sin(math.pi * u + p1 * 0.2) + 0.08 * math.sin(3 * math.pi * u)
            lane_sep = 0.035 * math.sin(math.tau * t)
            pts.append(rotate_xy(forward, curve + lane_sep, bearing_deg))

    elif archetype == "point_to_point":
        x, y = 0.0, 0.0
        pts.append((0.0, 0.0))
        base_rad = math.radians(bearing_deg)
        for i in range(1, n_points):
            t = i / (n_points - 1)
            heading = (
                base_rad
                + 0.42 * math.sin(2.3 * math.pi * t + p1)
                + 0.22 * math.cos(5.1 * math.pi * t + p2)
            )
            x += math.cos(heading) * 0.05
            y += math.sin(heading) * 0.05
            pts.append((x, y))

    elif archetype == "rolling_gravel":
        # Formato em oito orgânico / laço duplo de estradão
        for i in range(n_points):
            t = i / (n_points - 1)
            ang = t * math.tau
            x = math.sin(ang) + 0.14 * math.sin(3 * ang + p1)
            y = 0.62 * math.sin(2 * ang) + 0.10 * math.cos(3 * ang + p2) - 0.10 * math.cos(p2)
            x -= 0.14 * math.sin(p1)
            pts.append(rotate_xy(x, y, bearing_deg))

    else:  # interval_track (circuito plano alongado)
        laps = rng.choice([1, 2])
        for i in range(n_points):
            t = (i / (n_points - 1)) * laps
            ang = t * math.tau
            # Superelipse suave estilo circuito/avenida
            ca, sa = math.cos(ang), math.sin(ang)
            x = math.copysign(abs(ca) ** 0.75, ca) * 1.6 - 1.6
            y = math.copysign(abs(sa) ** 0.75, sa) * 0.38
            pts.append(rotate_xy(x, y, bearing_deg))

    return pts


def generate_elevations(
    archetype: str,
    n_points: int,
    base_alt_m: float,
    target_gain_m: float,
    rng: random.Random,
) -> list[float]:
    """Gera perfil altimétrico suave e realista calibrado para target_gain_m."""
    raw: list[float] = []
    n_hills = rng.randint(3, 6)
    phase = rng.uniform(0, math.tau)

    for i in range(n_points):
        t = i / (n_points - 1)
        if archetype == "switchbacks":
            # Subida contínua de montanha com pequenos platôs de respiro
            val = (
                0.88 * (t ** 1.08)
                + 0.06 * math.sin(4 * math.pi * t)
                + 0.03 * math.sin(11 * math.pi * t + phase)
            )
        elif archetype == "out_and_back":
            u = 1.0 - abs(2.0 * t - 1.0)
            val = 0.75 * (u ** 1.15) + 0.15 * (1 - math.cos(3 * math.pi * u)) * 0.5
        elif archetype == "point_to_point":
            # Dois colos/serras ao longo da travessia
            col1 = math.exp(-((t - 0.34) ** 2) / 0.022)
            col2 = 0.85 * math.exp(-((t - 0.76) ** 2) / 0.028)
            val = col1 + col2 + 0.12 * t + 0.05 * math.sin(9 * math.pi * t + phase)
        elif archetype == "rolling_gravel":
            val = (
                0.5 * (1 - math.cos(n_hills * math.tau * t))
                + 0.25 * math.sin(math.pi * t)
                + 0.08 * math.sin((n_hills * 2 + 1) * math.pi * t + phase)
            )
        elif archetype == "interval_track":
            val = 0.5 * (1 - math.cos(2 * math.tau * t)) + 0.2 * math.sin(6 * math.pi * t)
        else:  # loop
            val = (
                0.60 * math.sin(math.pi * t) ** 1.3
                + 0.28 * (1 - math.cos(3 * math.tau * t)) * 0.5
                + 0.08 * math.sin(7 * math.tau * t + phase) * math.sin(math.pi * t)
            )
        raw.append(val)

    # Calcula ganho acumulado bruto
    raw_gain = sum(max(0.0, raw[i] - raw[i - 1]) for i in range(1, len(raw)))
    scale = (target_gain_m / raw_gain) if raw_gain > 1e-6 else 0.0
    min_raw = min(raw)
    return [round(base_alt_m + (v - min_raw) * scale, 1) for v in raw]


def build_route_payload(spec: dict[str, Any], now_utc: datetime, seed_val: int) -> dict[str, Any]:
    rng = random.Random(seed_val)
    target_km: float = spec["km"]
    target_gain_m: float = spec["elev"]
    archetype: str = spec["archetype"]
    base_lat, base_lon, base_alt, bearing = spec["loc"]

    n_points = max(65, min(180, int(45 + target_km * 1.15)))
    xy = generate_raw_shape(archetype, n_points, rng, bearing)

    cos_lat = math.cos(math.radians(base_lat))
    unscaled_coords = [
        (base_lat + ny / 111.32, base_lon + nx / (111.32 * cos_lat))
        for nx, ny in xy
    ]
    raw_dist = sum(
        haversine_km(
            unscaled_coords[i - 1][0],
            unscaled_coords[i - 1][1],
            unscaled_coords[i][0],
            unscaled_coords[i][1],
        )
        for i in range(1, n_points)
    )
    factor = target_km / max(raw_dist, 0.001)
    coords = [
        (
            round(base_lat + (ny * factor) / 111.32, 6),
            round(base_lon + (nx * factor) / (111.32 * cos_lat), 6),
        )
        for nx, ny in xy
    ]

    alts = generate_elevations(archetype, n_points, base_alt, target_gain_m, rng)

    # Calcula horário de início e timestamps ponto a ponto com velocidade realista por inclinação
    days_ago: float = spec["days_ago"]
    start_hour: int = spec.get("hour", 6)
    start_day = (now_utc - timedelta(days=days_ago)).replace(
        hour=start_hour, minute=rng.randint(0, 45), second=0, microsecond=0
    )

    base_speed_kmh = spec.get("speed_kmh", 26.5)
    cur_time = start_day
    track_points = [
        {
            "longitude": coords[0][1],
            "latitude": coords[0][0],
            "altitudeInMeters": alts[0],
            "recordedAt": cur_time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
    ]

    for i in range(1, n_points):
        seg_km = haversine_km(coords[i - 1][0], coords[i - 1][1], coords[i][0], coords[i][1])
        d_alt = alts[i] - alts[i - 1]
        grade = (d_alt / (seg_km * 1000.0)) if seg_km > 0.005 else 0.0
        # Ajusta velocidade pela inclinação (mais lento subindo, mais rápido descendo)
        if grade > 0.01:
            eff_speed = max(9.5, base_speed_kmh / (1.0 + grade * 11.0))
        elif grade < -0.01:
            eff_speed = min(54.0, base_speed_kmh * (1.0 + min(abs(grade) * 5.0, 0.85)))
        else:
            eff_speed = base_speed_kmh * rng.uniform(0.95, 1.05)

        dt_sec = max(2.0, (seg_km / max(eff_speed, 5.0)) * 3600.0)
        cur_time = cur_time + timedelta(seconds=round(dt_sec))
        track_points.append(
            {
                "longitude": coords[i][1],
                "latitude": coords[i][0],
                "altitudeInMeters": alts[i],
                "recordedAt": cur_time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
        )

    return {
        "distanceInKm": round(target_km, 2),
        "elevationInMeters": round(target_gain_m, 1),
        "name": spec["name"],
        "description": spec["desc"],
        "startCity": spec["city"],
        "country": spec["country"],
        "isPublic": spec["public"],
        "difficulty": spec["diff"],
        "startTime": start_day.strftime("%Y-%m-%dT%H:%M:%S"),
        "endTime": cur_time.strftime("%Y-%m-%dT%H:%M:%S"),
        "trackPoints": track_points,
    }


# ---------------------------------------------------------------------------
# Âncoras geográficas reais (lat, lon, altitude_base_m, bearing_seguro_em_terra)
# ---------------------------------------------------------------------------

LOC = {
    # Brasil
    "sp_pinheiros": (-23.5875, -46.6980, 724.0, 165.0),
    "sp_usp": (-23.5614, -46.7308, 738.0, 115.0),
    "sp_jaragua": (-23.4650, -46.7535, 785.0, 310.0),
    "sp_estrada_velha": (-23.8350, -46.5120, 745.0, 145.0),
    "sp_romeiros": (-23.4380, -47.0050, 710.0, 285.0),
    "campos_jordao": (-22.7395, -45.5915, 1628.0, 45.0),
    "mantiqueira_itapeva": (-22.7580, -45.5450, 1660.0, 130.0),
    "campinas_joaquim": (-22.8880, -46.9490, 685.0, 75.0),
    "santos_orla": (-23.9685, -46.3350, 8.0, 255.0),
    "ubatuba_serra": (-23.4180, -45.0850, 24.0, 315.0),
    "rj_vista_chinesa": (-22.9715, -43.2495, 95.0, 290.0),
    "rj_barra_grumari": (-23.0120, -43.4150, 12.0, 250.0),
    "petropolis_itaipava": (-22.4650, -43.1750, 810.0, 35.0),
    "florianopolis_lagoa": (-27.6050, -48.4630, 18.0, 15.0),
    "sc_rio_do_rastro": (-28.3960, -49.5320, 430.0, 295.0),
    "bh_serra_curral": (-19.9650, -43.9220, 980.0, 125.0),
    "bento_vinhedos": (-29.1720, -51.5520, 540.0, 220.0),
    # Internacional
    "pt_sintra": (38.7920, -9.4050, 210.0, 250.0),
    "pt_estrela": (40.2950, -7.5650, 820.0, 325.0),
    "es_mallorca": (39.8180, 2.7980, 120.0, 45.0),
    "es_girona": (41.9830, 2.8240, 85.0, 290.0),
    "fr_alpe_dhuez": (45.0560, 6.0350, 725.0, 55.0),
    "it_stelvio": (46.5820, 10.5250, 1220.0, 225.0),
    "co_letras": (5.1450, -75.2650, 1850.0, 240.0),
    "cl_valle_nevado": (-33.3680, -70.3950, 1480.0, 85.0),
    "ar_bariloche": (-41.1050, -71.4520, 785.0, 275.0),
    "nl_amsterdam": (52.3120, 4.8850, 2.0, 195.0),
    "ch_zurich": (47.3350, 8.5650, 425.0, 135.0),
}


# ---------------------------------------------------------------------------
# Catálogo de 32 rotas para Lucas (Escalador, Gravel & Endurance)
# ---------------------------------------------------------------------------

LUCAS_ROUTES: list[dict[str, Any]] = [
    # --- Últimos 7 dias (popula o gráfico semanal em /status!) ---
    {
        "name": "Treino Matinal — Ciclovia Rio Pinheiros",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "out_and_back", "km": 34.5, "elev": 52.0, "diff": "FACIL",
        "public": True, "days_ago": 0, "hour": 6, "speed_kmh": 33.5, "photo_theme": "coastal_blue",
        "desc": "Giro rápido em Z2/Z3 pela margem oeste do Pinheiros. Asfalto seco, vento sul leve na volta.",
    },
    {
        "name": "Subida Cronometrada — Pico do Jaraguá",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_jaragua"],
        "archetype": "switchbacks", "km": 19.8, "elev": 585.0, "diff": "DIFICIL",
        "public": True, "days_ago": 1, "hour": 7, "speed_kmh": 21.0, "photo_theme": "sunset_serra",
        "desc": "4,5 km de escalada constante na Estrada Turística do Jaraguá testando cadência acima de 80 rpm.",
    },
    {
        "name": "Regenerativo Noturno — Cidade Universitária USP",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_usp"],
        "archetype": "loop", "km": 22.4, "elev": 145.0, "diff": "FACIL",
        "public": False, "days_ago": 2, "hour": 19, "speed_kmh": 27.0,
        "desc": "Treino solto privado na raia e subida leve da Biologia para soltar as pernas.",
    },
    {
        "name": "Clássica Estrada dos Romeiros — Cabreúva",
        "city": "Santana de Parnaíba", "country": "BR", "loc": LOC["sp_romeiros"],
        "archetype": "point_to_point", "km": 78.6, "elev": 1190.0, "diff": "MODERADA",
        "public": True, "days_ago": 4, "hour": 6, "speed_kmh": 27.5, "photo_theme": "forest_gravel",
        "desc": "Pelotão de sábado até Cabreúva com parada tradicional para café. Sobe-e-desce exigente.",
    },
    {
        "name": "Intervalos de Potência — Bolsão USP",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_usp"],
        "archetype": "interval_track", "km": 28.0, "elev": 68.0, "diff": "MODERADA",
        "public": False, "days_ago": 6, "hour": 6, "speed_kmh": 35.0,
        "desc": "5x5min em VO2máx no circuito plano fechado antes do trânsito abrir.",
    },
    # --- Semanas 2 a 5 ---
    {
        "name": "Desafio Serra do Rio do Rastro",
        "city": "Lauro Müller", "country": "BR", "loc": LOC["sc_rio_do_rastro"],
        "archetype": "switchbacks", "km": 36.4, "elev": 1480.0, "diff": "DIFICIL",
        "public": True, "days_ago": 9, "hour": 6, "speed_kmh": 18.5, "photo_theme": "alpine_dawn",
        "desc": "284 curvas até o mirante a 1.421m! Rampas de concreto passando de 15% nos quilômetros finais.",
    },
    {
        "name": "Gravel na Serra da Mantiqueira — Pico do Itapeva",
        "city": "Campos do Jordão", "country": "BR", "loc": LOC["mantiqueira_itapeva"],
        "archetype": "rolling_gravel", "km": 54.2, "elev": 1340.0, "diff": "DIFICIL",
        "public": True, "days_ago": 11, "hour": 7, "speed_kmh": 20.5, "photo_theme": "forest_gravel",
        "desc": "Estradões de terra batida e cascalho entre araucárias com vista para o Vale do Paraíba.",
    },
    {
        "name": "Circuito Horto Florestal — Campos do Jordão",
        "city": "Campos do Jordão", "country": "BR", "loc": LOC["campos_jordao"],
        "archetype": "loop", "km": 38.0, "elev": 740.0, "diff": "MODERADA",
        "public": True, "days_ago": 12, "hour": 8, "speed_kmh": 22.0,
        "desc": "Ar frio de montanha a 1.650m de altitude, trilhas largas e asfalto sombreado.",
    },
    {
        "name": "Commute Urbano — Casa ao Escritório",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "point_to_point", "km": 11.2, "elev": 88.0, "diff": "FACIL",
        "public": False, "days_ago": 14, "hour": 8, "speed_kmh": 22.5,
        "desc": "Deslocamento diário tranquilo pela ciclovia Faria Lima.",
    },
    {
        "name": "Rota Histórica — Caminhos do Mar (Estrada Velha)",
        "city": "São Bernardo do Campo", "country": "BR", "loc": LOC["sp_estrada_velha"],
        "archetype": "switchbacks", "km": 46.5, "elev": 980.0, "diff": "DIFICIL",
        "public": True, "days_ago": 17, "hour": 7, "speed_kmh": 23.0, "photo_theme": "sunset_serra",
        "desc": "Subida da Serra do Mar pelo asfalto histórico cercado pela Mata Atlântica preservada.",
    },
    {
        "name": "Vista Chinesa + Mesa do Imperador + Paineiras",
        "city": "Rio de Janeiro", "country": "BR", "loc": LOC["rj_vista_chinesa"],
        "archetype": "switchbacks", "km": 41.0, "elev": 1120.0, "diff": "DIFICIL",
        "public": True, "days_ago": 20, "hour": 6, "speed_kmh": 20.0, "photo_theme": "sunset_serra",
        "desc": "Trilogia clássica da Floresta da Tijuca ao amanhecer com visual do Cristo e da Lagoa.",
    },
    {
        "name": "Giro na Orla — Barra até Grumari e Prainha",
        "city": "Rio de Janeiro", "country": "BR", "loc": LOC["rj_barra_grumari"],
        "archetype": "out_and_back", "km": 52.8, "elev": 410.0, "diff": "MODERADA",
        "public": True, "days_ago": 21, "hour": 6, "speed_kmh": 30.5, "photo_theme": "coastal_blue",
        "desc": "Plano rápido pela Reserva seguido da subida curta e explosiva da Serra de Grumari.",
    },
    {
        "name": "Audax 150 — Circuito Vale Histórico & Serra",
        "city": "Campinas", "country": "BR", "loc": LOC["campinas_joaquim"],
        "archetype": "loop", "km": 156.4, "elev": 2240.0, "diff": "DIFICIL",
        "public": True, "days_ago": 25, "hour": 5, "speed_kmh": 26.8, "photo_theme": "sunset_serra",
        "desc": "Prova de longa distância passando por Joaquim Egídio, Morungaba e Amparo. Gestão de hidratação perfeita.",
    },
    {
        "name": "Gravel Noturno — Joaquim Egídio",
        "city": "Campinas", "country": "BR", "loc": LOC["campinas_joaquim"],
        "archetype": "rolling_gravel", "km": 33.6, "elev": 620.0, "diff": "MODERADA",
        "public": False, "days_ago": 27, "hour": 19, "speed_kmh": 21.5,
        "desc": "Teste de farol novo nas trilhas rurais de Joaquim Egídio.",
    },
    {
        "name": "Volta Completa da Lagoa da Conceição",
        "city": "Florianópolis", "country": "BR", "loc": LOC["florianopolis_lagoa"],
        "archetype": "loop", "km": 44.0, "elev": 530.0, "diff": "MODERADA",
        "public": True, "days_ago": 31, "hour": 7, "speed_kmh": 27.5,
        "desc": "Incluindo a subida das Sete Curvas até o Mirante da Mole.",
    },
    {
        "name": "Enoturismo & Pedal — Vale dos Vinhedos",
        "city": "Bento Gonçalves", "country": "BR", "loc": LOC["bento_vinhedos"],
        "archetype": "rolling_gravel", "km": 64.5, "elev": 1280.0, "diff": "DIFICIL",
        "public": True, "days_ago": 35, "hour": 7, "speed_kmh": 23.0, "photo_theme": "forest_gravel",
        "desc": "Serras gaúchas com colinas curtas e íngremes entre parreirais históricos.",
    },
    {
        "name": "Crista da Serra do Curral — Travessia",
        "city": "Belo Horizonte", "country": "BR", "loc": LOC["bh_serra_curral"],
        "archetype": "point_to_point", "km": 48.2, "elev": 1090.0, "diff": "DIFICIL",
        "public": True, "days_ago": 39, "hour": 6, "speed_kmh": 21.5,
        "desc": "Subidas duras em paralelepípedo e terra vermelha nos arredores de Nova Lima.",
    },
    {
        "name": "Teste de FTP 20min — Marginal Pinheiros",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "interval_track", "km": 31.0, "elev": 34.0, "diff": "MODERADA",
        "public": False, "days_ago": 42, "hour": 6, "speed_kmh": 36.2,
        "desc": "Protocolo de avaliação de limiar funcional (298W médios nos 20 minutos).",
    },
    {
        "name": "Serra de Petrópolis a Itaipava — Imperial",
        "city": "Petrópolis", "country": "BR", "loc": LOC["petropolis_itaipava"],
        "archetype": "point_to_point", "km": 68.0, "elev": 1150.0, "diff": "MODERADA",
        "public": True, "days_ago": 45, "hour": 7, "speed_kmh": 25.5,
        "desc": "Estrada União e Indústria com clima ameno de serra.",
    },
    {
        "name": "Litoral Norte — Ubatuba & Pé de Serra",
        "city": "Ubatuba", "country": "BR", "loc": LOC["ubatuba_serra"],
        "archetype": "out_and_back", "km": 58.4, "elev": 760.0, "diff": "MODERADA",
        "public": True, "days_ago": 49, "hour": 6, "speed_kmh": 26.0,
        "desc": " Rio-Santos com enseadas verdes e início das rampas de Taubaté.",
    },
    # --- Temporada Internacional & Clássicas de Montanha (52 a 88 dias atrás) ---
    {
        "name": "21 Virages — Escalada Alpe d'Huez",
        "city": "Bourg-d'Oisans", "country": "FR", "loc": LOC["fr_alpe_dhuez"],
        "archetype": "switchbacks", "km": 32.5, "elev": 1380.0, "diff": "DIFICIL",
        "public": True, "days_ago": 54, "hour": 8, "speed_kmh": 17.5, "photo_theme": "alpine_dawn",
        "desc": "As lendárias 21 curvas numeradas do Tour de France. Primeiros 3 km brutais a 10,5%!",
    },
    {
        "name": "Passo dello Stelvio — 48 Tornanti (Cima Coppi)",
        "city": "Bormio", "country": "IT", "loc": LOC["it_stelvio"],
        "archetype": "switchbacks", "km": 45.8, "elev": 1860.0, "diff": "DIFICIL",
        "public": True, "days_ago": 58, "hour": 7, "speed_kmh": 16.8, "photo_theme": "alpine_dawn",
        "desc": "Chegada a 2.758m de altitude sob paredes de neve nos Alpes Italianos.",
    },
    {
        "name": "Sa Calobra & Coll dels Reis — Mallorca",
        "city": "Pollença", "country": "ES", "loc": LOC["es_mallorca"],
        "archetype": "switchbacks", "km": 66.0, "elev": 1590.0, "diff": "DIFICIL",
        "public": True, "days_ago": 62, "hour": 7, "speed_kmh": 22.5, "photo_theme": "coastal_blue",
        "desc": "Descida até o mar Mediterrâneo e retorno pela curva de 270 graus (Nus de sa Corbata).",
    },
    {
        "name": "Torre da Serra da Estrela via Covilhã",
        "city": "Covilhã", "country": "PT", "loc": LOC["pt_estrela"],
        "archetype": "switchbacks", "km": 59.0, "elev": 1680.0, "diff": "DIFICIL",
        "public": True, "days_ago": 66, "hour": 8, "speed_kmh": 19.5,
        "desc": "Ponto mais alto de Portugal continental (1.993m), vento forte no planalto granítico.",
    },
    {
        "name": "Sintra — Cabo da Roca & Guincho",
        "city": "Sintra", "country": "PT", "loc": LOC["pt_sintra"],
        "archetype": "loop", "km": 51.5, "elev": 890.0, "diff": "MODERADA",
        "public": True, "days_ago": 68, "hour": 8, "speed_kmh": 24.5,
        "desc": "Floresta úmida do Parque da Pena até o ponto mais ocidental da Europa.",
    },
    {
        "name": "Mítico Alto de Letras — Andes Colombianos",
        "city": "Mariquita", "country": "CO", "loc": LOC["co_letras"],
        "archetype": "switchbacks", "km": 118.0, "elev": 2850.0, "diff": "DIFICIL",
        "public": True, "days_ago": 74, "hour": 5, "speed_kmh": 17.8, "photo_theme": "alpine_dawn",
        "desc": "A subida mais longa do mundo: do calor tropical ao páramo andino acima de 3.600m!",
    },
    {
        "name": "40 Curvas até Valle Nevado — Cordilheira",
        "city": "Santiago", "country": "CL", "loc": LOC["cl_valle_nevado"],
        "archetype": "switchbacks", "km": 62.0, "elev": 1940.0, "diff": "DIFICIL",
        "public": True, "days_ago": 79, "hour": 7, "speed_kmh": 18.2,
        "desc": "Escalada alpina passando por Farellones com condores sobrevoando o cânion.",
    },
    {
        "name": "Giro Solto Pré-Viagem — Pinheiros",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "out_and_back", "km": 24.0, "elev": 35.0, "diff": "FACIL",
        "public": False, "days_ago": 81, "hour": 7, "speed_kmh": 29.0,
        "desc": "Checagem mecânica de câmbio e freios antes de embalar a bike no mala-bike.",
    },
    {
        "name": "Gran Fondo Mantiqueira 120K",
        "city": "Campos do Jordão", "country": "BR", "loc": LOC["campos_jordao"],
        "archetype": "point_to_point", "km": 122.5, "elev": 2380.0, "diff": "DIFICIL",
        "public": True, "days_ago": 84, "hour": 6, "speed_kmh": 24.2,
        "desc": "Travessia completa das cristas da Mantiqueira em ritmo de prova.",
    },
    {
        "name": "Recovery Spin — Parque Villa-Lobos & Pinheiros",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "loop", "km": 16.5, "elev": 28.0, "diff": "FACIL",
        "public": False, "days_ago": 85, "hour": 17, "speed_kmh": 24.0,
        "desc": "Giro leve pós-prova com batimento abaixo de 125 bpm.",
    },
    {
        "name": "Circuito Completo USP + Subida do Cavalinho",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_usp"],
        "archetype": "loop", "km": 42.0, "elev": 520.0, "diff": "MODERADA",
        "public": True, "days_ago": 87, "hour": 6, "speed_kmh": 28.0,
        "desc": "6 repetições na rampa do Cavalinho combinadas com voltas na raia olímpica.",
    },
    {
        "name": "Calibragem de Sensores & Rolo Outdoor",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_usp"],
        "archetype": "interval_track", "km": 9.4, "elev": 18.0, "diff": "FACIL",
        "public": False, "days_ago": 89, "hour": 18, "speed_kmh": 28.5,
        "desc": "Ajuste fino de bike fit, altura do selim e medidor de potência.",
    },
]


# ---------------------------------------------------------------------------
# Catálogo de 28 rotas para Marina (Triathlon, Speed & Bikepacking Costeiro)
# ---------------------------------------------------------------------------

MARINA_ROUTES: list[dict[str, Any]] = [
    # --- Últimos 7 dias (gráfico semanal de Marina em /status!) ---
    {
        "name": "Simulado Triathlon 90K — Ciclovia Expressa",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "interval_track", "km": 88.5, "elev": 140.0, "diff": "MODERADA",
        "public": True, "days_ago": 0, "hour": 5, "speed_kmh": 36.8, "photo_theme": "coastal_blue",
        "desc": "Bloco específico de Ironman 70.3 na clipagem aerodinâmica (NP 215W, zero vácuo).",
    },
    {
        "name": "Transição Brick Curta — Raia USP",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_usp"],
        "archetype": "interval_track", "km": 26.0, "elev": 48.0, "diff": "FACIL",
        "public": False, "days_ago": 2, "hour": 6, "speed_kmh": 34.5,
        "desc": "Treino rápido seguido de 5 km de corrida na transição.",
    },
    {
        "name": "Giro Costeiro — Orla de Santos a Guaiúba",
        "city": "Santos", "country": "BR", "loc": LOC["santos_orla"],
        "archetype": "out_and_back", "km": 47.2, "elev": 265.0, "diff": "MODERADA",
        "public": True, "days_ago": 3, "hour": 6, "speed_kmh": 31.5, "photo_theme": "coastal_blue",
        "desc": "Travessia de balsa cedo e ritmo forte pelas praias do Guarujá.",
    },
    {
        "name": "Deslocamento Café & Pão de Fermentação Natural",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "loop", "km": 14.8, "elev": 115.0, "diff": "FACIL",
        "public": True, "days_ago": 5, "hour": 8, "speed_kmh": 23.5,
        "desc": "Coffee ride descontraído de domingo pelos bairros arborizados de Pinheiros.",
    },
    # --- Semanas 2 a 5 ---
    {
        "name": "Endurance Z2 — Romeiros até Pirapora",
        "city": "Santana de Parnaíba", "country": "BR", "loc": LOC["sp_romeiros"],
        "archetype": "out_and_back", "km": 62.0, "elev": 880.0, "diff": "MODERADA",
        "public": True, "days_ago": 8, "hour": 6, "speed_kmh": 27.2,
        "desc": "Controle de zona cardíaca nas colinas curtas até o santuário de Pirapora.",
    },
    {
        "name": "TT Aero Test — Vento Cruzado na Marginal",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "interval_track", "km": 40.2, "elev": 55.0, "diff": "MODERADA",
        "public": False, "days_ago": 10, "hour": 6, "speed_kmh": 37.4,
        "desc": "Testando roda perfil 60mm dianteira com rajadas laterais.",
    },
    {
        "name": "Volta da Ilha Sul — Florianópolis",
        "city": "Florianópolis", "country": "BR", "loc": LOC["florianopolis_lagoa"],
        "archetype": "loop", "km": 74.5, "elev": 910.0, "diff": "DIFICIL",
        "public": True, "days_ago": 13, "hour": 6, "speed_kmh": 28.4, "photo_theme": "coastal_blue",
        "desc": "Ribeirão da Ilha, Campeche e Lagoa no circuito do Ironman Brasil!",
    },
    {
        "name": "Reconhecimento Percurso IM Floripa — 110K",
        "city": "Florianópolis", "country": "BR", "loc": LOC["florianopolis_lagoa"],
        "archetype": "out_and_back", "km": 112.0, "elev": 780.0, "diff": "DIFICIL",
        "public": True, "days_ago": 15, "hour": 6, "speed_kmh": 33.0, "photo_theme": "coastal_blue",
        "desc": "Duas voltas longas nas vias expressas da ilha mantendo nutrição de 80g carbo/hora.",
    },
    {
        "name": "Soltura Pós-Viagem — Ciclovia Pinheiros",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "out_and_back", "km": 20.5, "elev": 26.0, "diff": "FACIL",
        "public": False, "days_ago": 17, "hour": 17, "speed_kmh": 26.5,
        "desc": " trinta minutos leves só para ativar circulação.",
    },
    {
        "name": "Estrada Parque Joaquim Egídio — Morungaba",
        "city": "Campinas", "country": "BR", "loc": LOC["campinas_joaquim"],
        "archetype": "point_to_point", "km": 82.0, "elev": 1320.0, "diff": "DIFICIL",
        "public": True, "days_ago": 19, "hour": 6, "speed_kmh": 26.5, "photo_theme": "sunset_serra",
        "desc": "Treino específico de força em subida com coroa grande nos falsos planos.",
    },
    {
        "name": "Orla Carioca — Leblon, Reserva & Recreio",
        "city": "Rio de Janeiro", "country": "BR", "loc": LOC["rj_barra_grumari"],
        "archetype": "out_and_back", "km": 64.0, "elev": 320.0, "diff": "MODERADA",
        "public": True, "days_ago": 23, "hour": 5, "speed_kmh": 32.2,
        "desc": "Amanhecer dourado na ciclovia Tim Maia e retão aerodinâmico da Reserva.",
    },
    {
        "name": "Subida das Paineiras pelo Jardim Botânico",
        "city": "Rio de Janeiro", "country": "BR", "loc": LOC["rj_vista_chinesa"],
        "archetype": "switchbacks", "km": 27.5, "elev": 690.0, "diff": "MODERADA",
        "public": True, "days_ago": 24, "hour": 7, "speed_kmh": 20.5,
        "desc": "Sombra fresca das árvores centenárias e estrada fechada para carros.",
    },
    {
        "name": "Commute Matinal — Vila Madalena",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_usp"],
        "archetype": "point_to_point", "km": 8.6, "elev": 135.0, "diff": "FACIL",
        "public": False, "days_ago": 27, "hour": 8, "speed_kmh": 19.5,
        "desc": "Ladeiras curtas de bairro com mochila leve.",
    },
    {
        "name": "Serras de Campos — Baú & São Bento do Sapucaí",
        "city": "Campos do Jordão", "country": "BR", "loc": LOC["campos_jordao"],
        "archetype": "point_to_point", "km": 71.0, "elev": 1460.0, "diff": "DIFICIL",
        "public": True, "days_ago": 30, "hour": 7, "speed_kmh": 23.2, "photo_theme": "sunset_serra",
        "desc": "Visual espetacular da Pedra do Baú ao fundo durante toda a segunda metade.",
    },
    {
        "name": "Tiros de Cadência Alta — USP",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_usp"],
        "archetype": "interval_track", "km": 32.0, "elev": 75.0, "diff": "FACIL",
        "public": False, "days_ago": 33, "hour": 6, "speed_kmh": 34.0,
        "desc": "Séries neuromusculares a 105–115 rpm no plano.",
    },
    {
        "name": "Litoral Paulista — Santos a Itanhaém Express",
        "city": "Santos", "country": "BR", "loc": LOC["santos_orla"],
        "archetype": "out_and_back", "km": 96.0, "elev": 190.0, "diff": "MODERADA",
        "public": True, "days_ago": 36, "hour": 5, "speed_kmh": 34.8,
        "desc": "Quase 100 km planos em pelotão alinhado com revezamento a cada 2 minutos.",
    },
    {
        "name": "Pico do Jaraguá — Dupla Repetição",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_jaragua"],
        "archetype": "switchbacks", "km": 31.5, "elev": 1060.0, "diff": "DIFICIL",
        "public": True, "days_ago": 40, "hour": 6, "speed_kmh": 20.8,
        "desc": "Duas subidas completas sem colocar o pé no chão para ganhar resistência muscular.",
    },
    # --- Bikepacking & Training Camps Internacionais (44 a 78 dias atrás) ---
    {
        "name": "Rocacorba & Els Àngels — Girona Pro Loop",
        "city": "Girona", "country": "ES", "loc": LOC["es_girona"],
        "archetype": "loop", "km": 84.0, "elev": 1620.0, "diff": "DIFICIL",
        "public": True, "days_ago": 44, "hour": 8, "speed_kmh": 24.8, "photo_theme": "forest_gravel",
        "desc": "O quintal de treino do WorldTour na Catalunha! Estradas secundárias impecáveis.",
    },
    {
        "name": "Costa Brava Coastal Ride — Tossa de Mar",
        "city": "Girona", "country": "ES", "loc": LOC["es_girona"],
        "archetype": "point_to_point", "km": 92.5, "elev": 1180.0, "diff": "MODERADA",
        "public": True, "days_ago": 46, "hour": 8, "speed_kmh": 27.5, "photo_theme": "coastal_blue",
        "desc": "Curvas panorâmicas debruçadas sobre falésias turquesas na Catalunha.",
    },
    {
        "name": "Polders & Diques do Rio Amstel",
        "city": "Amsterdã", "country": "NL", "loc": LOC["nl_amsterdam"],
        "archetype": "loop", "km": 68.0, "elev": 42.0, "diff": "FACIL",
        "public": True, "days_ago": 51, "hour": 9, "speed_kmh": 33.2,
        "desc": "Ciclovias holandesas perfeitas ao longo do Rio Amstel passando por moinhos históricos.",
    },
    {
        "name": "Volta ao Lago de Zurique (Zürichsee)",
        "city": "Zurique", "country": "CH", "loc": LOC["ch_zurich"],
        "archetype": "loop", "km": 89.0, "elev": 640.0, "diff": "MODERADA",
        "public": True, "days_ago": 55, "hour": 7, "speed_kmh": 29.8, "photo_theme": "alpine_dawn",
        "desc": "Contorno completo do lago cristalino com os Alpes suíços nevados no horizonte.",
    },
    {
        "name": "Circuito Chico & Cerro Catedral — Patagônia",
        "city": "San Carlos de Bariloche", "country": "AR", "loc": LOC["ar_bariloche"],
        "archetype": "rolling_gravel", "km": 63.5, "elev": 1140.0, "diff": "DIFICIL",
        "public": True, "days_ago": 61, "hour": 9, "speed_kmh": 23.4, "photo_theme": "alpine_dawn",
        "desc": "Lagos Nahuel Huapi e Moreno cercados por bosques patagônicos e picos andinos.",
    },
    {
        "name": "Bikepacking Ruta de los Siete Lagos (Etapa 1)",
        "city": "San Carlos de Bariloche", "country": "AR", "loc": LOC["ar_bariloche"],
        "archetype": "point_to_point", "km": 128.0, "elev": 1820.0, "diff": "DIFICIL",
        "public": True, "days_ago": 63, "hour": 7, "speed_kmh": 22.8, "photo_theme": "forest_gravel",
        "desc": "Alforjes leves de bikepacking cruzando a Patagônia argentina até Villa La Angostura.",
    },
    {
        "name": "Treino Fechado Pré-Prova — Pinheiros",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "interval_track", "km": 36.0, "elev": 44.0, "diff": "FACIL",
        "public": False, "days_ago": 67, "hour": 6, "speed_kmh": 35.5,
        "desc": "Ativação de véspera com 3 tiros curtos de 90 segundos no ritmo alvo.",
    },
    {
        "name": "Enseadas de Ubatuba — Prumirim & Félix",
        "city": "Ubatuba", "country": "BR", "loc": LOC["ubatuba_serra"],
        "archetype": "out_and_back", "km": 49.0, "elev": 610.0, "diff": "MODERADA",
        "public": True, "days_ago": 70, "hour": 6, "speed_kmh": 26.4,
        "desc": "Topes curtos com vista para as ilhas do litoral norte.",
    },
    {
        "name": "Giro Regenerativo — Ibirapuera & Pinheiros",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_pinheiros"],
        "archetype": "loop", "km": 18.2, "elev": 75.0, "diff": "FACIL",
        "public": False, "days_ago": 73, "hour": 7, "speed_kmh": 24.0,
        "desc": "Pedal leve conversando após bloco pesado de volume.",
    },
    {
        "name": "Desafio Caminhos da Serra — Itaipava",
        "city": "Petrópolis", "country": "BR", "loc": LOC["petropolis_itaipava"],
        "archetype": "loop", "km": 76.0, "elev": 1240.0, "diff": "DIFICIL",
        "public": True, "days_ago": 76, "hour": 6, "speed_kmh": 25.2,
        "desc": "Circuito serrano com asfalto liso e neblina leve nas primeiras horas.",
    },
    {
        "name": "Checkup de Posição Aero TT",
        "city": "São Paulo", "country": "BR", "loc": LOC["sp_usp"],
        "archetype": "interval_track", "km": 15.0, "elev": 22.0, "diff": "FACIL",
        "public": False, "days_ago": 78, "hour": 18, "speed_kmh": 33.8,
        "desc": "Ajuste de apoios de cotovelo no clip aerodinâmico.",
    },
]


# ---------------------------------------------------------------------------
# Fluxo principal de Seeding
# ---------------------------------------------------------------------------


def ensure_user_and_login(base_url: str, user_payload: dict[str, Any], make_admin: bool = False) -> str:
    email = user_payload["email"]
    password = user_payload["password"]
    try:
        api_request(base_url, "POST", "/api/user", payload=user_payload)
        print(f"  [+] Usuário criado: {user_payload['name']} <{email}>")
    except RuntimeError as exc:
        if "409" in str(exc) or "Já existe" in str(exc) or "duplicate" in str(exc).lower():
            print(f"  [=] Usuário já existente, reutilizando: <{email}>")
        else:
            # Verifica no banco se o usuário já existe antes de falhar
            raise

    if make_admin:
        if run_psql(f"UPDATE users SET role = 'ADMIN' WHERE email = '{email}';"):
            print(f"  [*] Perfil ADMIN habilitado para <{email}>")

    login_resp = api_request(
        base_url, "POST", "/api/auth/login", payload={"email": email, "password": password}
    )
    return login_resp["accessToken"]


def seed_athlete(
    base_url: str,
    user_payload: dict[str, Any],
    goals_payload: list[dict[str, Any]],
    routes_specs: list[dict[str, Any]],
    now_utc: datetime,
    seed_offset: int,
    make_admin: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    print(f"\n==> Configurando atleta: {user_payload['name']}")
    token = ensure_user_and_login(base_url, user_payload, make_admin=make_admin)

    # Verifica rotas já existentes para evitar duplicação caso o script seja reexecutado
    existing_page = api_request(base_url, "GET", "/api/routes/my?size=200", token=token)
    existing_names = {r["name"] for r in existing_page.get("content", [])}

    # Cria metas se o usuário ainda não tiver metas cadastradas
    existing_goals = api_request(base_url, "GET", "/api/goal", token=token) or []
    if not existing_goals:
        api_request(base_url, "POST", "/api/goal", payload=goals_payload, token=token)
        # Retroage created_at das metas no Postgres para contabilizar todo o histórico de 95 dias
        email = user_payload["email"]
        run_psql(
            f"UPDATE goals SET created_at = CURRENT_DATE - INTERVAL '95 days' "
            f"WHERE user_id = (SELECT id FROM users WHERE email = '{email}');"
        )
        print(f"  [+] {len(goals_payload)} metas criadas (unidades: km, metros, rides, horas)")
    else:
        print(f"  [=] {len(existing_goals)} metas já existentes, mantendo.")

    created_routes: list[dict[str, Any]] = list(existing_page.get("content", []))
    new_count = 0
    photo_count = 0

    for idx, spec in enumerate(routes_specs):
        if spec["name"] in existing_names:
            continue

        payload = build_route_payload(spec, now_utc, seed_offset + idx * 17)
        created = api_request(base_url, "POST", "/api/routes", payload=payload, token=token)
        created_routes.append(created)
        new_count += 1

        if spec.get("photo_theme"):
            png1 = generate_landscape_png(spec["photo_theme"], seed_offset + idx * 31)
            alt_theme = "sunset_serra" if spec["photo_theme"] != "sunset_serra" else "alpine_dawn"
            images = [(f"registro_{idx + 1}_a.png", png1)]
            if idx % 2 == 0:
                png2 = generate_landscape_png(alt_theme, seed_offset + idx * 31 + 7)
                images.append((f"registro_{idx + 1}_b.png", png2))
            upload_multipart_images(base_url, created["id"], images, token)
            photo_count += len(images)

    # Caso nenhuma rota nova tenha sido criada mas metas existam, força atualização da 1ª meta para recalcular
    if new_count == 0 and existing_goals:
        g0 = existing_goals[0]
        api_request(
            base_url,
            "PUT",
            f"/api/goal/{g0['id']}",
            payload={
                "name": g0["name"],
                "description": g0["description"],
                "targetValue": g0["targetValue"],
                "unit": g0["unit"],
                "deadLine": g0["deadLine"],
            },
            token=token,
        )

    print(
        f"  [+] {new_count} novas rotas gravadas (total: {len(created_routes)}) | "
        f"{photo_count} fotos enviadas ao MinIO"
    )
    return token, created_routes


def seed_cross_comments(
    base_url: str,
    lucas_token: str,
    lucas_routes: list[dict[str, Any]],
    marina_token: str,
    marina_routes: list[dict[str, Any]],
) -> None:
    print("\n==> Populando interações e comentários nas rotas públicas...")
    comments_on_lucas = [
        "Que altimetria absurda! Como estava o asfalto nas curvas finais?",
        "Salvei o GPX aqui para fazer no próximo mês, traçado animal!",
        "Ritmo muito constante na subida, parabéns pelo treino!",
        "Essa região tem um visual incrível ao amanhecer.",
        "Baita longão! Quantas paradas de hidratação você fez?",
        "Esses switchbacks no mapa ficaram perfeitos!",
    ]
    comments_on_marina = [
        "Velocidade média insana no plano! Posição aero está super encaixada.",
        "Esse percurso costeiro é bom demais quando o vento ajuda!",
        "Ótima consistência de zona aeróbica, excelente preparação pro 70.3!",
        "Bikepacking nessa rota está no topo da minha lista, que fotos lindas!",
        "Belo bloco de transição! A ciclovia estava vazia nesse horário?",
        "Vou roubar essa rota pro meu treino regenerativo de domingo!",
    ]

    added = 0
    lucas_pub = [r for r in lucas_routes if r.get("isPublic")]
    marina_pub = [r for r in marina_routes if r.get("isPublic")]

    for idx, route in enumerate(lucas_pub[:6]):
        existing = api_request(base_url, "GET", f"/api/routes/{route['id']}/comments", token=marina_token) or []
        if not existing:
            api_request(
                base_url,
                "POST",
                f"/api/routes/{route['id']}/comments",
                payload={"content": comments_on_lucas[idx % len(comments_on_lucas)]},
                token=marina_token,
            )
            added += 1
            if idx % 2 == 0:
                api_request(
                    base_url,
                    "POST",
                    f"/api/routes/{route['id']}/comments",
                    payload={"content": "Valeu Marina! Asfalto estava ótimo, recomendo sair bem cedo!"},
                    token=lucas_token,
                )
                added += 1

    for idx, route in enumerate(marina_pub[:6]):
        existing = api_request(base_url, "GET", f"/api/routes/{route['id']}/comments", token=lucas_token) or []
        if not existing:
            api_request(
                base_url,
                "POST",
                f"/api/routes/{route['id']}/comments",
                payload={"content": comments_on_marina[idx % len(comments_on_marina)]},
                token=lucas_token,
            )
            added += 1
            if idx % 2 == 1:
                api_request(
                    base_url,
                    "POST",
                    f"/api/routes/{route['id']}/comments",
                    payload={"content": "Obrigada Lucas! Saindo às 5h30 dá pra girar livre sem vento contra."},
                    token=marina_token,
                )
                added += 1

    print(f"  [+] {added} comentários publicados entre os atletas.")


def resolve_default_url() -> str:
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cluster.env")
    if os.path.isfile(env_path):
        with open(env_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("APP_VIP="):
                    vip = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if vip:
                        return f"http://{vip}"
    return "http://192.168.1.241"


def main() -> int:
    default_url = resolve_default_url()
    parser = argparse.ArgumentParser(description="Popula o BikeTracker com dados sintéticos realistas.")
    parser.add_argument(
        "--url",
        default=default_url,
        help=f"URL base da aplicação BikeTracker (padrão: {default_url})",
    )
    args = parser.parse_args()

    now_utc = datetime.now(timezone.utc)
    today = now_utc.date()

    print("==================================================================")
    print(" BikeTracker — Seeder de Dados Sintéticos (PostGIS + MinIO)")
    print(f" Endpoint: {args.url}")
    print("==================================================================")

    health = api_request(args.url, "GET", "/api/health")
    print(f"Healthcheck da API: {health}")

    lucas_user = {
        "name": "Lucas Andrade",
        "email": "lucas@biketracker.com",
        "password": "Tracker2026!",
        "age": 31,
        "weight": 71.5,
        "bornAt": "1995-04-18T00:00:00",
        "tipoSanguineo": "O+",
    }
    lucas_goals = [
        {
            "name": "Base Trimestral 1.200 km",
            "description": "Construir base sólida de resistência aeróbica somando estrada e gravel.",
            "targetValue": 1200.0,
            "unit": "km",
            "deadLine": (today + timedelta(days=30)).isoformat(),
        },
        {
            "name": "Temporada de Montanha (35.000 m)",
            "description": "Acumular ganho vertical equivalente a 4x o Monte Everest em subidas de serra.",
            "targetValue": 35000.0,
            "unit": "metros",
            "deadLine": (today + timedelta(days=45)).isoformat(),
        },
        {
            "name": "Consistência no Selim (40 treinos)",
            "description": "Manter frequência regular de treinos semanais sem falhar blocos.",
            "targetValue": 40.0,
            "unit": "rides",
            "deadLine": (today + timedelta(days=25)).isoformat(),
        },
        {
            "name": "Volume Endurance (90 horas)",
            "description": "Horas acumuladas em movimento para preparação de Gran Fondo.",
            "targetValue": 90.0,
            "unit": "horas",
            "deadLine": (today + timedelta(days=60)).isoformat(),
        },
        {
            "name": "Bloco Fechado de Primavera (Expirado)",
            "description": "Meta encerrada do ciclo anterior para acompanhamento histórico de evolução.",
            "targetValue": 2000.0,
            "unit": "km",
            "deadLine": (today - timedelta(days=12)).isoformat(),
        },
    ]

    marina_user = {
        "name": "Marina Costa",
        "email": "marina@biketracker.com",
        "password": "Tracker2026!",
        "age": 28,
        "weight": 59.0,
        "bornAt": "1998-09-07T00:00:00",
        "tipoSanguineo": "A-",
    }
    marina_goals = [
        {
            "name": "25 Treinos Específicos Triathlon",
            "description": "Completar o ciclo completo de sessões específicas antes da prova alvo.",
            "targetValue": 25.0,
            "unit": "rides",
            "deadLine": (today + timedelta(days=20)).isoformat(),
        },
        {
            "name": "Meta 1.800 km Aero & Bikepacking",
            "description": "Volume total combinando simulados de Ironman 70.3 e viagens costeiras.",
            "targetValue": 1800.0,
            "unit": "km",
            "deadLine": (today + timedelta(days=40)).isoformat(),
        },
        {
            "name": "75 Horas de Zona 2 Aeróbica",
            "description": "Eficiência metabólica em pedais contínuos de média e longa duração.",
            "targetValue": 75.0,
            "unit": "horas",
            "deadLine": (today + timedelta(days=50)).isoformat(),
        },
        {
            "name": "Força Específica em Serra (22.000 m)",
            "description": "Ganho altimétrico para melhorar potência sustentada em percursos ondulados.",
            "targetValue": 22000.0,
            "unit": "metros",
            "deadLine": (today + timedelta(days=55)).isoformat(),
        },
    ]

    lucas_token, lucas_routes = seed_athlete(
        args.url, lucas_user, lucas_goals, LUCAS_ROUTES, now_utc, seed_offset=1000, make_admin=True
    )
    marina_token, marina_routes = seed_athlete(
        args.url, marina_user, marina_goals, MARINA_ROUTES, now_utc, seed_offset=5000, make_admin=False
    )

    seed_cross_comments(args.url, lucas_token, lucas_routes, marina_token, marina_routes)

    # Resumo final consultando o endpoint real de estatísticas (/api/home/stats) de cada atleta
    print("\n==================================================================")
    print(" Resumo Consolidado na API (/api/home/stats)")
    print("==================================================================")
    for label, email, token in [
        ("Lucas Andrade (ADMIN + Atleta)", lucas_user["email"], lucas_token),
        ("Marina Costa (Atleta)", marina_user["email"], marina_token),
    ]:
        stats = api_request(args.url, "GET", "/api/home/stats", token=token)
        print(
            f" * {label} [{email} | senha: Tracker2026!]\n"
            f"   - Rotas: {stats['totalRides']} | "
            f"Distância total: {stats['totalDistanceKm']:.1f} km | "
            f"Elevação acumulada: {stats['totalElevationMeters']:.0f} m\n"
            f"   - Metas cadastradas: {len(stats['activeGoals'])} | "
            f"Dias ativos na última semana: {sum(1 for d in stats['weeklyChart'] if d['distanceKm'] > 0)}/7"
        )

    print("==================================================================")
    return 0


if __name__ == "__main__":
    sys.exit(main())
