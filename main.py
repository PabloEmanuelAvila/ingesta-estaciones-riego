import os
import datetime
from zoneinfo import ZoneInfo
from arcgis.gis import GIS
from arcgis.features import FeatureLayer, FeatureLayerCollection
import pandas as pd
from sqlalchemy import create_engine, text

NAN = float("nan")  # pandas lo inserta como NULL en la base

def limpiar_numero(valor):
    """Convierte texto o números de AGOL ('643,71') a float.
    Si el dato falta o no es un número devuelve NaN (NULL en la base), NO 0."""
    if valor is None or pd.isna(valor):
        return NAN
    try:
        return float(str(valor).strip().replace(',', '.'))
    except (ValueError, TypeError):
        return NAN

def buscar_columna(df, patrones):
    """
    Busca dentro del DataFrame una columna que contenga alguno de los patrones indicados,
    ignorando mayúsculas, espacios y caracteres especiales.
    """
    for col in df.columns:
        col_limpia = col.lower().replace(" ", "").replace("(", "").replace(")", "").replace("/", "")
        for patron in patrones:
            patron_limpio = patron.lower().replace(" ", "").replace("(", "").replace(")", "").replace("/", "")
            if patron_limpio in col_limpia:
                return col
    return None

def ejecutar_ingesta():
    agol_user = os.environ.get("AGOL_USER")
    agol_pass = os.environ.get("AGOL_PASS")
    item_id = os.environ.get("AGOL_ITEM_ID")
    db_url = os.environ.get("DATABASE_URL")

    if not all([agol_user, agol_pass, item_id, db_url]):
        raise ValueError("Faltan variables de entorno obligatorias.")

    print(f"[{datetime.datetime.now()}] Conectando a ArcGIS Online...")
    gis = GIS("https://www.arcgis.com", agol_user, agol_pass)

    item = gis.content.get(item_id)
    if item is None:
        raise ValueError(f"No se encontró el ítem con ID {item_id}.")

    feature_layer = None
    try:
        flc = FeatureLayerCollection.fromitem(item)
        if flc and len(flc.layers) > 0:
            feature_layer = flc.layers[0]
    except Exception:
        pass

    if feature_layer is None and hasattr(item, 'url') and item.url:
        feature_layer = FeatureLayer(item.url, gis=gis)

    if feature_layer is None:
        raise ValueError(f"No se pudo extraer una FeatureLayer válida del ítem '{item.title}'.")

    # 1. Filtrar las estaciones de interés
    # 30226 se mantiene (mide caudal, no está en la planilla CDE) + las 25 de la planilla
    # estaciones_cde.xlsx. Se excluye 30206: no mide caudal y ya no figura en la planilla vigente.
    codigos_objetivo = (
        '30226',
        '30190', '30060', '30299', '30192', '30142', '30167', '30170',
        '30174', '30175', '30193', '30429', '30441', '30183', '30173',
        '30491', '60003', '30552', '30494', '30558', '30488', '30181',
        '3101', '30727', '2470', '2471',
    )
    codigos_str = ",".join([f"'{c}'" for c in codigos_objetivo])
    where_clause = f"Codigo IN ({codigos_str})"

    print(f"Consultando estaciones filtradas: {codigos_objetivo}")
    sdf = feature_layer.query(where=where_clause).sdf

    if sdf.empty:
        print("No se encontraron registros para las estaciones indicadas.")
        return

    # aviso si alguna estación pedida no volvió en la consulta
    encontrados = set(sdf['Codigo'].astype(str)) if 'Codigo' in sdf.columns else set()
    faltantes = [c for c in codigos_objetivo if c not in encontrados]
    if faltantes:
        print(f"ADVERTENCIA: la capa no devolvió estas estaciones: {faltantes}")

    # Imprimir columnas para diagnóstico en los logs de GitHub Actions
    print("--- COLUMNAS ENCONTRADAS EN LA CAPA AGOL ---")
    print(list(sdf.columns))
    print("--------------------------------------------")

    engine = create_engine(db_url)
    fecha_actual = datetime.datetime.now(ZoneInfo("America/Argentina/Buenos_Aires"))

    # 2. Datos fijos (Tabla 'estaciones')
    col_codigo = buscar_columna(sdf, ['codigo']) or 'Codigo'
    col_nombre = buscar_columna(sdf, ['nombre']) or 'Nombre'
    col_propietario = buscar_columna(sdf, ['propietario'])
    col_ciudad = buscar_columna(sdf, ['ciudad'])
    col_lat = buscar_columna(sdf, ['latitud', 'lat']) or 'Latitud'
    col_lon = buscar_columna(sdf, ['longitud', 'lon']) or 'Longitud'
    col_tipo_estacion = buscar_columna(sdf, ['tipo de estación', 'tipodeestacion'])

    print(f"Columna de tipo de estación detectada: '{col_tipo_estacion}'")

    df_estaciones = pd.DataFrame()
    df_estaciones['codigo'] = sdf[col_codigo].astype(str)
    df_estaciones['nombre'] = sdf[col_nombre]
    df_estaciones['propietario'] = sdf[col_propietario] if col_propietario else 'Sin propietario'
    df_estaciones['ciudad'] = sdf[col_ciudad] if col_ciudad else 'Sin ciudad'
    df_estaciones['latitud'] = sdf[col_lat]
    df_estaciones['longitud'] = sdf[col_lon]
    df_estaciones['tipo_estacion'] = sdf[col_tipo_estacion] if col_tipo_estacion else None

    with engine.begin() as conn:
        for _, row in df_estaciones.iterrows():
            sql = text("""
                INSERT INTO estaciones (codigo, nombre, propietario, ciudad, latitud, longitud, tipo_estacion)
                VALUES (:codigo, :nombre, :propietario, :ciudad, :latitud, :longitud, :tipo_estacion)
                ON CONFLICT (codigo) DO UPDATE SET
                    nombre = EXCLUDED.nombre,
                    propietario = EXCLUDED.propietario,
                    ciudad = EXCLUDED.ciudad,
                    latitud = EXCLUDED.latitud,
                    longitud = EXCLUDED.longitud,
                    tipo_estacion = EXCLUDED.tipo_estacion;
            """)
            conn.execute(sql, row.to_dict())

    # 3. Datos dinámicos (Tabla 'lecturas_estaciones')
    # Se usan los nombres exactos de la capa cuando existen; si no, se busca por patrón
    col_caudal = 'Caudal_ls' if 'Caudal_ls' in sdf.columns else buscar_columna(sdf, ['caudal_ls', 'caudal'])
    col_nivel = 'Nivel_m' if 'Nivel_m' in sdf.columns else buscar_columna(sdf, ['nivel_m', 'nivel'])
    col_ultima = 'UltimaActualizacion' if 'UltimaActualizacion' in sdf.columns else buscar_columna(sdf, ['ultimaactualizacion'])
    col_temperatura = 'Temperatura_C' if 'Temperatura_C' in sdf.columns else buscar_columna(sdf, ['temperatura'])
    col_radiacion = 'RadiacionSolar_wm2' if 'RadiacionSolar_wm2' in sdf.columns else buscar_columna(sdf, ['radiación', 'radiacion solar'])
    col_viento = 'VelocidadViento_kmhs' if 'VelocidadViento_kmhs' in sdf.columns else buscar_columna(sdf, ['velocidad del viento', 'viento'])
    col_presion = 'Presion_hPa' if 'Presion_hPa' in sdf.columns else buscar_columna(sdf, ['presión', 'presion'])
    col_lluvia_20min = 'Lluvia_mm_20min' if 'Lluvia_mm_20min' in sdf.columns else buscar_columna(sdf, ['lluvia_mm_20min', '20min'])
    col_lluvia_1hs = 'Lluvia_mm_1hs' if 'Lluvia_mm_1hs' in sdf.columns else buscar_columna(sdf, ['lluvia_mm_1hs'])
    col_lluvia_3hs = 'Lluvia_mm_3hs' if 'Lluvia_mm_3hs' in sdf.columns else buscar_columna(sdf, ['lluvia_mm_3hs'])
    col_lluvia_6hs = 'Lluvia_mm_6hs' if 'Lluvia_mm_6hs' in sdf.columns else buscar_columna(sdf, ['lluvia_mm_6hs'])
    col_lluvia_12hs = 'Lluvia_mm_12hs' if 'Lluvia_mm_12hs' in sdf.columns else buscar_columna(sdf, ['lluvia_mm_12hs'])
    col_lluvia_24hs = 'Lluvia_mm_24hs' if 'Lluvia_mm_24hs' in sdf.columns else buscar_columna(sdf, ['lluvia_mm_24hs'])
    col_lluvia_dia = 'Lluvia_mm_Dia' if 'Lluvia_mm_Dia' in sdf.columns else buscar_columna(sdf, ['lluvia_mm_dia'])
    col_lluvia_7dias = 'Lluvia_mm_7dias' if 'Lluvia_mm_7dias' in sdf.columns else buscar_columna(sdf, ['lluvia_mm_7dias'])
    col_lluvia_30dias = 'Lluvia_mm_30dias' if 'Lluvia_mm_30dias' in sdf.columns else buscar_columna(sdf, ['lluvia_mm_30dias'])
    col_lluvia_anio = 'Lluvia_mm_año_hidrol' if 'Lluvia_mm_año_hidrol' in sdf.columns else buscar_columna(sdf, ['lluvia_mm_año_hidrol', 'año_hidrol'])

    print(f"Columna de caudal: '{col_caudal}' | nivel: '{col_nivel}' | última actualización: '{col_ultima}'")
    print("--- COLUMNAS METEOROLÓGICAS DETECTADAS ---")
    for etiqueta, col in [
        ('temperatura', col_temperatura), ('radiación solar', col_radiacion),
        ('viento', col_viento), ('presión', col_presion),
        ('lluvia 20min', col_lluvia_20min), ('lluvia 1hs', col_lluvia_1hs), ('lluvia 3hs', col_lluvia_3hs),
        ('lluvia 6hs', col_lluvia_6hs), ('lluvia 12hs', col_lluvia_12hs), ('lluvia 24hs', col_lluvia_24hs),
        ('lluvia día', col_lluvia_dia), ('lluvia 7 días', col_lluvia_7dias),
        ('lluvia 30 días', col_lluvia_30dias), ('lluvia año hidrológico', col_lluvia_anio),
    ]:
        print(f"  {etiqueta}: '{col}'")
    print("--------------------------------------------")

    df_lecturas = pd.DataFrame()
    df_lecturas['codigo_estacion'] = sdf[col_codigo].astype(str)

    if col_caudal:
        df_lecturas['caudal_ls'] = sdf[col_caudal].apply(limpiar_numero)
    else:
        print("ADVERTENCIA: No se encontró la columna de caudal.")
        df_lecturas['caudal_ls'] = NAN

    if col_nivel:
        df_lecturas['nivel_m'] = sdf[col_nivel].apply(limpiar_numero)
    else:
        print("ADVERTENCIA: No se encontró la columna de nivel.")
        df_lecturas['nivel_m'] = NAN

    columnas_meteo = {
        'temperatura_c': col_temperatura,
        'radiacion_solar_wm2': col_radiacion,
        'velocidad_viento_kmh': col_viento,
        'presion_hpa': col_presion,
        'precipitacion_20min_mm': col_lluvia_20min,
        'precipitacion_1hs_mm': col_lluvia_1hs,
        'precipitacion_3hs_mm': col_lluvia_3hs,
        'precipitacion_6hs_mm': col_lluvia_6hs,
        'precipitacion_12hs_mm': col_lluvia_12hs,
        'precipitacion_24hs_mm': col_lluvia_24hs,
        'precipitacion_dia_mm': col_lluvia_dia,
        'precipitacion_7dias_mm': col_lluvia_7dias,
        'precipitacion_30dias_mm': col_lluvia_30dias,
        'precipitacion_anio_hidrologico_mm': col_lluvia_anio,
    }
    for nombre_destino, col_origen in columnas_meteo.items():
        df_lecturas[nombre_destino] = sdf[col_origen].apply(limpiar_numero) if col_origen else NAN

    # hora de la última medición según la capa (AGOL guarda las fechas en UTC)
    if col_ultima:
        serie_ultima = sdf[col_ultima]
        if pd.api.types.is_numeric_dtype(serie_ultima):
            # epoch en milisegundos (formato crudo de AGOL)
            df_lecturas['ultima_actualizacion'] = pd.to_datetime(serie_ultima, unit='ms', utc=True, errors='coerce')
        else:
            df_lecturas['ultima_actualizacion'] = pd.to_datetime(serie_ultima, utc=True, errors='coerce')
    else:
        print("ADVERTENCIA: No se encontró UltimaActualizacion.")
        df_lecturas['ultima_actualizacion'] = pd.NaT

    df_lecturas['fecha_registro'] = fecha_actual

    # diagnóstico en el log: valor, hora de medición y antigüedad del dato
    diag = df_lecturas[['codigo_estacion', 'caudal_ls', 'nivel_m', 'ultima_actualizacion']].copy()
    diag['min_desde_medicion'] = ((pd.Timestamp.now(tz='UTC') - diag['ultima_actualizacion'])
                                  .dt.total_seconds() / 60).round(0)
    print("Lecturas a insertar:")
    print(diag.to_string(index=False))

    print(f"Insertando {len(df_lecturas)} lecturas en Supabase...")
    df_lecturas.to_sql(
        'lecturas_estaciones',
        engine,
        if_exists='append',
        index=False,
        method='multi'
    )
    print("¡Ingesta finalizada con éxito!")

if __name__ == "__main__":
    ejecutar_ingesta()