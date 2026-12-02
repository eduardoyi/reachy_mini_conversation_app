"""The morning page: from 7:00 to 10:00 the e-ink resting card shows the day, the weather and a phrase of the day.

The weather is the temperature now with today's high, low and conditions; the page is redrawn every half hour so
the temperature now stays current.

The phrase is in Spanish (spoken at home) with its Italian under it, picked by date so each day has its own. Its
drawing is made once and kept with the other drawings. The page replaces Reachy's own resting card only in that
window and only while privacy is off; any screen someone asks for still shows over it and idles back to it. Logs
carry no forecast or phrases, only failures.
"""

import asyncio
import logging
from typing import Callable
from datetime import date, time, datetime, timedelta
from dataclasses import dataclass

from PIL import Image

from reachy_mini_conversation_app.privacy import PRIVACY
from reachy_mini_conversation_app.weather import WeatherError, WeatherService, condition, condition_key
from reachy_mini_conversation_app.eink_display import EInkDisplay, DrawingError, render_morning_page


logger = logging.getLogger(__name__)

MORNING_START = time(7, 0)
MORNING_END = time(10, 0)
CHECK_S = 60.0
WEATHER_REFRESH = timedelta(minutes=30)  # Open-Meteo updates the temperature now every 15 minutes

WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
MONTHS = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)


@dataclass(frozen=True)
class MorningPhrase:
    """A phrase of the day: what to draw, the phrase in Spanish and in Italian."""

    subject: str
    spanish: str
    italian: str


# Short everyday sentences a 2- and 4-year-old can follow, each a scene to draw.
MORNING_PHRASES: tuple[MorningPhrase, ...] = (
    MorningPhrase(
        "a dog running after a ball", "El perro corre detrás de la pelota.", "Il cane corre dietro alla palla."
    ),
    MorningPhrase("a cat sleeping on a sofa", "El gato duerme en el sofá.", "Il gatto dorme sul divano."),
    MorningPhrase(
        "a cow eating grass in a field", "La vaca come hierba en el campo.", "La mucca mangia l'erba nel prato."
    ),
    MorningPhrase("a horse jumping over a fence", "El caballo salta la valla.", "Il cavallo salta lo steccato."),
    MorningPhrase("a bird singing on a branch", "El pájaro canta en la rama.", "L'uccellino canta sul ramo."),
    MorningPhrase("a fish swimming in the sea", "El pez nada en el mar.", "Il pesce nuota nel mare."),
    MorningPhrase("a bear eating honey", "El oso come miel.", "L'orso mangia il miele."),
    MorningPhrase("a rabbit eating a carrot", "El conejo come una zanahoria.", "Il coniglio mangia una carota."),
    MorningPhrase(
        "a butterfly flying over a flower", "La mariposa vuela sobre la flor.", "La farfalla vola sul fiore."
    ),
    MorningPhrase("a frog jumping into a pond", "La rana salta al agua.", "La rana salta nell'acqua."),
    MorningPhrase("a turtle walking slowly", "La tortuga camina muy despacio.", "La tartaruga cammina piano piano."),
    MorningPhrase(
        "an elephant spraying water with its trunk",
        "El elefante se ducha con la trompa.",
        "L'elefante fa la doccia con la proboscide.",
    ),
    MorningPhrase("a lion roaring", "El león ruge muy fuerte.", "Il leone ruggisce forte."),
    MorningPhrase(
        "a giraffe eating leaves from a tall tree",
        "La jirafa come hojas del árbol.",
        "La giraffa mangia le foglie dell'albero.",
    ),
    MorningPhrase(
        "a monkey swinging from a tree", "El mono se columpia en el árbol.", "La scimmia si dondola sull'albero."
    ),
    MorningPhrase("a mouse eating cheese", "El ratón come queso.", "Il topo mangia il formaggio."),
    MorningPhrase("ducks swimming in a pond", "Los patos nadan en el estanque.", "Le anatre nuotano nello stagno."),
    MorningPhrase("a hen with her chicks", "La gallina cuida a sus pollitos.", "La gallina cura i suoi pulcini."),
    MorningPhrase("a pig playing in the mud", "El cerdo juega en el barro.", "Il maiale gioca nel fango."),
    MorningPhrase("a fluffy sheep", "La oveja tiene mucha lana.", "La pecora ha tanta lana."),
    MorningPhrase("a child eating a red apple", "Me como una manzana roja.", "Mangio una mela rossa."),
    MorningPhrase("a monkey peeling a banana", "El mono pela un plátano.", "La scimmia sbuccia una banana."),
    MorningPhrase(
        "a child squeezing oranges into a glass",
        "Exprimimos naranjas para el zumo.",
        "Spremiamo le arance per il succo.",
    ),
    MorningPhrase("a bowl of strawberries", "Las fresas son rojas y dulces.", "Le fragole sono rosse e dolci."),
    MorningPhrase("bread coming out of an oven", "El pan sale caliente del horno.", "Il pane esce caldo dal forno."),
    MorningPhrase(
        "a child drinking a glass of milk at breakfast",
        "Desayuno un vaso de leche.",
        "A colazione bevo un bicchiere di latte.",
    ),
    MorningPhrase(
        "a family eating breakfast together", "Desayunamos todos juntos.", "Facciamo colazione tutti insieme."
    ),
    MorningPhrase("a chick hatching from an egg", "El pollito sale del huevo.", "Il pulcino esce dall'uovo."),
    MorningPhrase(
        "a child eating an ice cream cone in summer", "En verano comemos helado.", "D'estate mangiamo il gelato."
    ),
    MorningPhrase(
        "a child sharing cookies with a friend",
        "Comparto mis galletas con mi amigo.",
        "Divido i miei biscotti con il mio amico.",
    ),
    MorningPhrase("a train going into a tunnel", "El tren entra en el túnel.", "Il treno entra nella galleria."),
    MorningPhrase(
        "children getting on a city bus",
        "Subimos al autobús para ir al cole.",
        "Saliamo sull'autobus per andare a scuola.",
    ),
    MorningPhrase(
        "a car stopped at a red traffic light",
        "El coche para en el semáforo rojo.",
        "La macchina si ferma al semaforo rosso.",
    ),
    MorningPhrase(
        "an airplane flying above the clouds",
        "El avión vuela por encima de las nubes.",
        "L'aereo vola sopra le nuvole.",
    ),
    MorningPhrase("a sailboat on the sea", "El barco navega por el mar.", "La barca naviga sul mare."),
    MorningPhrase("a child riding a bicycle", "Monto en bicicleta sin ruedines.", "Vado in bici senza rotelle."),
    MorningPhrase(
        "a yellow Lisbon tram going up a hill", "El tranvía amarillo sube la cuesta.", "Il tram giallo sale in salita."
    ),
    MorningPhrase("the sun rising over the city", "Sale el sol: ¡buenos días!", "Sorge il sole: buongiorno!"),
    MorningPhrase("the moon over a sleeping town", "Por la noche sale la luna.", "Di notte esce la luna."),
    MorningPhrase(
        "a child watching a shooting star",
        "Pido un deseo a la estrella fugaz.",
        "Esprimo un desiderio alla stella cadente.",
    ),
    MorningPhrase(
        "a rainbow after the rain", "Después de la lluvia sale el arcoíris.", "Dopo la pioggia arriva l'arcobaleno."
    ),
    MorningPhrase("a child planting a tree", "Plantamos un árbol en el jardín.", "Piantiamo un albero in giardino."),
    MorningPhrase("a child smelling a flower", "Huelo una flor muy bonita.", "Annuso un fiore molto bello."),
    MorningPhrase("autumn leaves falling from a tree", "En otoño caen las hojas.", "In autunno cadono le foglie."),
    MorningPhrase(
        "roasted chestnuts in a paper cone", "Las castañas asadas están calientes.", "Le caldarroste sono calde."
    ),
    MorningPhrase("a child putting on shoes", "Me pongo los zapatos yo solo.", "Mi metto le scarpe da solo."),
    MorningPhrase("a child wearing a sun hat", "Con sol me pongo el sombrero.", "Col sole mi metto il cappello."),
    MorningPhrase(
        "a child in rain boots jumping in puddles",
        "Salto en los charcos con las botas.",
        "Salto nelle pozzanghere con gli stivali.",
    ),
    MorningPhrase(
        "children playing ball in a park", "Jugamos a la pelota en el parque.", "Giochiamo a palla al parco."
    ),
    MorningPhrase("a father reading a story to a child", "Papá me lee un cuento.", "Papà mi legge una storia."),
    MorningPhrase(
        "a child asleep in bed with a teddy bear", "Duermo con mi osito de peluche.", "Dormo con il mio orsacchiotto."
    ),
    MorningPhrase(
        "a child building a sandcastle on the beach",
        "Hago un castillo de arena en la playa.",
        "Faccio un castello di sabbia in spiaggia.",
    ),
    MorningPhrase(
        "a child eating soup with a spoon", "Me como la sopa con la cuchara.", "Mangio la minestra con il cucchiaio."
    ),
    MorningPhrase(
        "a child brushing teeth", "Me lavo los dientes antes de dormir.", "Mi lavo i denti prima di dormire."
    ),
    MorningPhrase("a child washing hands with soap", "Me lavo las manos con jabón.", "Mi lavo le mani con il sapone."),
    MorningPhrase(
        "a family walking under an umbrella in the rain",
        "Cuando llueve, abrimos el paraguas.",
        "Quando piove, apriamo l'ombrello.",
    ),
    MorningPhrase(
        "a cozy house with smoke from the chimney", "En casa se está calentito.", "A casa si sta al calduccio."
    ),
    MorningPhrase("a child opening a door with a key", "Abro la puerta con la llave.", "Apro la porta con la chiave."),
    MorningPhrase(
        "an alarm clock ringing in the morning",
        "Suena el despertador: ¡todos arriba!",
        "Suona la sveglia: tutti in piedi!",
    ),
    MorningPhrase("two brothers hugging", "Mi hermano y yo nos abrazamos.", "Io e mio fratello ci abbracciamo."),
)


def phrase_for(day: date) -> MorningPhrase:
    """Return the phrase of the day for ``day``; consecutive days never repeat."""
    return MORNING_PHRASES[day.toordinal() % len(MORNING_PHRASES)]


class MorningPage:
    """Put the morning page up as the resting card each morning and take it down after."""

    def __init__(
        self,
        display: EInkDisplay,
        weather: WeatherService | None,
        *,
        now: Callable[[], datetime] = datetime.now,
        privacy_on: Callable[[], bool] = lambda: PRIVACY.on,
    ) -> None:
        """Use ``weather`` for the forecast (None: the page has no weather); ``now`` is local time."""
        self._display = display
        self._weather = weather
        self._now = now
        self._privacy_on = privacy_on
        self._page: tuple[datetime, bytes] | None = None
        self._picture: tuple[date, Image.Image | None] | None = None
        self._showing = False

    async def run(self) -> None:
        """Check every minute until cancelled."""
        logger.info("Morning page on the e-ink screen enabled (%s-%s)", MORNING_START, MORNING_END)
        while True:
            try:
                await self.check()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # the watcher must outlive any one bad morning
                logger.warning("Morning page check failed: %s", type(error).__name__)
            await asyncio.sleep(CHECK_S)

    async def check(self) -> None:
        """Make the morning page the resting card inside the window, and Reachy's own card again after it."""
        now = self._now()
        if not MORNING_START <= now.time() < MORNING_END or self._privacy_on():
            if self._showing:
                self._showing = False
                if not self._privacy_on():  # privacy keeps its own card
                    self._display.set_resting_card(None)
            return
        if self._page is None or self._page[0].date() != now.date() or now - self._page[0] >= WEATHER_REFRESH:
            self._page = (now, await self._render(now.date()))
        # Every minute, so the page comes back after privacy is switched off; unchanged, it is not redrawn.
        self._display.set_resting_card(self._page[1])
        self._showing = True

    async def _render(self, day: date) -> bytes:
        """Draw ``day``'s page; a failed forecast keeps today's earlier page, else leaves the weather out."""
        phrase = phrase_for(day)
        sky, temperature, temperatures, conditions = None, "", "", ""
        if self._weather is not None:
            try:
                forecast = await self._weather.forecast()
            except WeatherError as error:
                logger.warning("Morning page has no weather: %s", error)
                if self._page is not None and self._page[0].date() == day:
                    return self._page[1]
            else:
                today = forecast.today
                sky = condition_key(today.code)
                temperature = f"{round(forecast.temperature)}°"
                temperatures = f"{round(today.high)}° / {round(today.low)}°"
                conditions = condition(today.code, "es").capitalize()
        if self._picture is None or self._picture[0] != day:
            try:
                picture: Image.Image | None = await self._display.drawing(phrase.subject)
            except DrawingError as error:
                logger.warning("Morning page has no picture: %s", error)
                picture = None
            self._picture = (day, picture)
        return render_morning_page(
            WEEKDAYS[day.weekday()],
            f"{day.day} de {MONTHS[day.month - 1]}",
            phrase.spanish,
            phrase.italian,
            sky=sky,
            temperature=temperature,
            temperatures=temperatures,
            conditions=conditions,
            picture=self._picture[1],
        )
