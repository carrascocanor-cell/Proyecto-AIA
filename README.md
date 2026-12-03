# Autonomous Investment Agent

Proyecto personal para aprender a investigar mercados y desarrollar un sistema
de análisis de inversiones por etapas. No promete rentabilidad.

## Análisis local

El analizador lee precios históricos de un archivo CSV. Sus resultados son
descriptivos, no recomendaciones de inversión.

El CSV debe tener las columnas `date` y `close`, con fechas diarias en formato
`YYYY-MM-DD`, ordenadas de más antigua a más reciente. El formato de cabecera
es:

```csv
date,close
```

El proyecto no incluye precios de muestra ni datos de mercado.

## Ejecutar el análisis

Desde la carpeta del proyecto:

```powershell
python -m investment_agent ruta\a\precios.csv
```

El análisis usa una media móvil de 20 observaciones por defecto. Puedes elegir
otra ventana con `--window`:

```powershell
python -m investment_agent ruta\a\precios.csv --window 5
```

Si no hay suficientes observaciones para calcular la media móvil, el programa
indicará que se abstiene de evaluar la tendencia.

## Descargar precios diarios de BTC desde Kraken

El adaptador consulta el endpoint público de datos OHLC de Kraken para
`XBTUSD`. Solo obtiene datos de mercado: no usa API keys, no accede a cuentas y
no puede enviar operaciones. Kraken documenta hasta 720 velas OHLC; durante
nuestra comprobación observamos 721 entradas, incluida la vela abierta. El
adaptador descarta siempre la última entrada, sin depender de un número fijo
de velas. Las fechas del CSV se expresan como fechas de calendario UTC.

Desde la carpeta del proyecto, descarga las velas cerradas a un CSV:

```powershell
python -m investment_agent.market_data.kraken --output data\crypto\kraken_xbtusd_1d.csv
```

Después, analiza ese CSV con el programa existente:

```powershell
python -m investment_agent data\crypto\kraken_xbtusd_1d.csv --window 20
```

El archivo de destino solo se reemplaza después de validar la respuesta y
escribir correctamente un archivo temporal en la misma carpeta. Si la descarga,
la validación o la escritura fallan, se conserva el CSV anterior. Los CSV
descargados en `data\crypto` no se incluyen en Git.

## Backtest SMA(20)

El motor independiente compara una estrategia larga o en efectivo basada en
SMA(20) con Buy & Hold. La señal se calcula al cierre del día y se simula su
ejecución al cierre del día siguiente. Esa ejecución exactamente al cierre
siguiente es una hipótesis simplificada y no garantiza un precio alcanzable en
operaciones reales.

La estrategia comienza en efectivo, no usa apalancamiento ni posiciones cortas,
y no ejecuta la última señal si no existe un cierre posterior. Se comparan el
periodo completo y un periodo operativo común que comienza en la primera fecha
en que la estrategia puede ejecutar una señal; ambas carteras de cada
comparación usan fechas y capital inicial equivalentes. Las fechas diarias
ausentes se rechazan.

Las posiciones al final del periodo se valoran al último cierre, sin una venta
forzada. El informe separa el valor de mercado (efectivo más BTC al último
cierre) del valor hipotético de liquidación, que estima el efectivo neto si la
posición abierta se vendiera a ese cierre descontando deslizamiento y comisión.
La liquidación es solo una métrica: no añade una ejecución a la simulación.
El drawdown se calcula sobre la curva diaria a valor de mercado.

El informe identifica las fechas inicial y final, el número de observaciones y
el hash SHA-256 de los mismos bytes del CSV que se analizaron.

Indica explícitamente el capital y los costes por lado en puntos básicos (bps):

```powershell
python -m investment_agent.backtest data\crypto\kraken_xbtusd_1d.csv --capital 10000 --commission-bps 0 --slippage-bps 0
```

En cada compra, el precio simulado incluye deslizamiento adverso; la venta
también lo incluye. Las comisiones se aplican al valor ejecutado. Los valores
de coste deben corresponder al escenario que se quiere estudiar: cero bps es
un resultado bruto, no una estimación realista. El informe separa comisiones,
deslizamiento, ejecuciones y operaciones completas, y calcula rentabilidad y
drawdown máximo.

El cierre diario no revela la trayectoria intradía, el spread, la liquidez ni
los precios que habrían estado disponibles durante la ejecución. El historial
reciente de BTC/USD tampoco basta para demostrar robustez, y estas pruebas
sintéticas solo verifican las fórmulas, no la rentabilidad de la estrategia.

Antes de optimizar estrategias, separaremos los datos cronológicamente en un
periodo de investigación y otro de validación. Los parámetros se desarrollarán
solo con el periodo de investigación; el periodo de validación permanecerá
intacto hasta congelar estrategia, costes y reglas. No seleccionaremos ni
ajustaremos estrategias según los resultados del periodo reservado. Cada
evaluación registrará el hash del CSV y los supuestos usados. Con el historial
reciente disponible, no se debe asumir que un corte concreto produce una
validación estadísticamente suficiente.

## Historial OHLCV local en SQLite (V0.4.2)

El archivo recomendado es `data/market_data.sqlite3`. La base, sus diarios y
`data/backups/` están excluidos de Git. El siguiente ejemplo realiza una única
descarga pública de velas diarias BTC/USD cuando se ejecuta manualmente.
Kraken entrega como máximo 720 entradas recientes, incluida la vela abierta,
que se descarta. Consulta la [documentación del endpoint](https://docs.kraken.com/api-reference/market-data/get-ohlc-data).

```python
from pathlib import Path

from investment_agent.market_data.kraken import fetch_daily_ohlcv
from investment_agent.market_data.models import AdjustmentType, AssetClass, Instrument, SessionCloseConvention
from investment_agent.market_data.storage import MarketDataStorage

Path("data").mkdir(exist_ok=True)
instrument = Instrument(
    "btc-usd-spot", AssetClass.CRYPTOCURRENCY, "spot", "kraken", "XBTUSD",
    "USD", "24/7", "UTC", SessionCloseConvention.UTC_INTERVAL_BOUNDARY, "btc",
)
series_id = "btc-usd-kraken-1d"
with MarketDataStorage() as store:
    store.register_series(
        series_id, "kraken-xbtusd", instrument, source="public_ohlc",
        interval="1d", adjustment_type=AdjustmentType.RAW, volume_unit="BTC",
    )
    result = store.ingest(
        series_id, lambda: fetch_daily_ohlcv(instrument_id=instrument.instrument_id, volume_unit="BTC")
    )
    with store.snapshot() as watermark:
        versions = store.load_series_as_of_version(series_id, watermark)
```

Guarda el identificador de serie y el watermark para repetir la lectura de las
mismas versiones tras futuras correcciones. Para un corte aproximado por hora,
usa `load_series_as_of_time` con una fecha UTC explícita. Los
intentos y sus contadores quedan en `ingestion_batches` y los precios se
guardan como texto decimal exacto.

Para respaldar la base, usa `store.backup(ruta)` con un archivo nuevo en
un directorio existente. Conserva una copia en otro disco. Para restaurar, abre
primero la copia con `MarketDataStorage`, ejecuta `check_integrity()`,
comprueba el watermark y consulta una serie conocida. Cierra las conexiones a
la base de trabajo antes de cambiar la aplicación a la ruta de la copia
verificada. Conserva la base anterior hasta aceptar la restauración.

Consulta el [diseño](docs/design/v0.4.2-storage.md) y la
[auditoría reproducible](docs/design/v0.4.2-audit.md).



## Escáner multiactivo (V0.5)

El escáner analiza series ya registradas y cargadas en SQLite. Pasa los IDs
exactos del universo y la hora UTC de evaluación. Cada serie se analiza
por separado, con una única instantánea SQLite para todo el universo.

```python
from datetime import datetime, timezone

from investment_agent.market_data.storage import MarketDataStorage
from investment_agent.market_scanner import scan_market

with MarketDataStorage() as store:
    universe = ["btc-usd-kraken-1d", "eth-usd-kraken-1d"]
    result = scan_market(store, universe, datetime.now(timezone.utc))
    for item in result.signals:
        print(item.series_id, item.bar_end_utc, item.signal, item.indicators)
```

V0.5 calcula SMA(20), EMA(50), RSI(14), ATR(14) y media de volumen de 20
velas observadas. EMA se inicializa con una media simple. RSI y ATR emplean
el suavizado de Wilder. Un indicador devuelve `None` si faltan las
observaciones necesarias y la media de volumen requiere una ventana completa
con volumen conocido. Las ventanas cuentan velas observadas y admiten huecos,
sin imputar datos ni comprobar la frescura de cada serie.

La señal es `long` si cierre > SMA > EMA, `short` si cierre < SMA < EMA,
`wait` en los demás casos con medias disponibles y `abstain` durante el
calentamiento. RSI, ATR y volumen acompañan la señal como diagnóstico.
Un ID desconocido produce `KeyError`. El escáner devuelve el cierre y la
versión de la última vela usada. Guarda universo, corte UTC y watermark.
Para repetir el análisis en la misma base, pasa `watermark=result.watermark`
junto con el corte original y usa el mismo código.

La selección exige que la vela haya cerrado y que la ingesta, la
finalización del lote y cualquier publicación conocida estén dentro del
corte. Aplica esos filtros y el watermark antes de escoger la revisión
de cada vela. El corte por hora usa las marcas registradas en SQLite.
El escaneo genera resultados de análisis sin consultas externas, órdenes
ni invocaciones de agentes.

Verificación local con Python 3.15.2 y SQLite 3.53.4. Pasaron 102 pruebas
con `python -m unittest discover -s tests -q`. Los casos de V0.5 comprueban
las fórmulas, el aislamiento de series, el calentamiento, la exclusión de
ingestas y publicaciones futuras y la reproducción con un watermark anterior.

## Ejecutar las pruebas

No hace falta instalar pytest; se usa el módulo de pruebas incluido con Python:

```powershell
python -m unittest discover -s tests -v
```

## Límites y siguientes etapas

La consulta devuelve un historial diario reciente, no un historial completo
para backtests de varios años. El analizador descriptivo actual no comprueba si
faltan días; el motor de backtesting sí los rechaza.

Los siguientes pasos serán evaluar otros proveedores y mercados por separado,
investigar estrategias con costes y datos históricos adecuados y, más adelante,
añadir simulación y controles de riesgo. Esta versión no conecta a servicios de
trading ni ejecuta órdenes.
