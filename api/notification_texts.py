"""Texts of the targeted notifications (tips, energy, parcels, sponsored), in the app's languages.

Kept apart from the logic so a translation can be checked at a glance: every key has
en, it, es and ca, with the same {placeholders}.
"""

from __future__ import annotations

from typing import Any

# Appliance categories, as the partner catalogue names them, with the words that
# point to each one in a free-text appliance name ("Lavatrice Bosch WAN28").
CATEGORY_WORDS: dict[str, tuple[str, ...]] = {
    "washing machine": ("washing machine", "washer", "lavatrice", "lavadora", "rentadora", "waschmaschine"),
    "dryer": ("dryer", "asciugatrice", "secadora", "assecadora"),
    "dishwasher": ("dishwasher", "lavastoviglie", "lavavajillas", "rentaplats"),
    "refrigerator": ("refrigerator", "fridge", "frigorifero", "frigo", "nevera", "frigorífico", "frigorific", "freezer"),
    "oven": ("oven", "forno", "horno", "forn"),
    "hob": ("hob", "cooktop", "piano cottura", "induzione", "placa", "vitroceràmica", "vitrocerámica"),
    "microwave": ("microwave", "microonde", "microondas", "microones"),
    "coffee machine": ("coffee", "espresso", "caffè", "macchina del caffè", "cafetera", "cafetera"),
}

# Appliances worth moving to cheap hours (the off-peak advice).
SHIFTABLE = ("washing machine", "dishwasher", "dryer", "oven")

APPLIANCE_NAMES: dict[str, dict[str, str]] = {
    "washing machine": {"en": "washing machine", "it": "lavatrice", "es": "lavadora", "ca": "rentadora"},
    "dryer": {"en": "dryer", "it": "asciugatrice", "es": "secadora", "ca": "assecadora"},
    "dishwasher": {"en": "dishwasher", "it": "lavastoviglie", "es": "lavavajillas", "ca": "rentaplats"},
    "refrigerator": {"en": "fridge", "it": "frigorifero", "es": "frigorífico", "ca": "frigorífic"},
    "oven": {"en": "oven", "it": "forno", "es": "horno", "ca": "forn"},
    "hob": {"en": "hob", "it": "piano cottura", "es": "placa", "ca": "placa"},
    "microwave": {"en": "microwave", "it": "microonde", "es": "microondas", "ca": "microones"},
    "coffee machine": {"en": "coffee machine", "it": "macchina del caffè", "es": "cafetera", "ca": "cafetera"},
}

# Two tips per category and three general ones: one a day, about an appliance the user owns.
TIPS: dict[str, list[dict[str, str]]] = {
    "washing machine": [
        {"en": "Wash at 30 °C: most loads come out just as clean and use about 40% less energy.",
         "it": "Lava a 30 °C: quasi tutti i carichi vengono puliti uguale e consumi circa il 40% in meno.",
         "es": "Lava a 30 °C: casi todas las coladas quedan igual de limpias y gastas un 40% menos.",
         "ca": "Renta a 30 °C: gairebé totes les rentades queden igual de netes i gastes un 40% menys."},
        {"en": "Run full loads and clean the filter every month: the drum works less and lasts longer.",
         "it": "Fai carichi pieni e pulisci il filtro ogni mese: il cestello lavora meno e dura di più.",
         "es": "Haz cargas completas y limpia el filtro cada mes: el tambor trabaja menos y dura más.",
         "ca": "Fes càrregues completes i neteja el filtre cada mes: el tambor treballa menys i dura més."},
    ],
    "dryer": [
        {"en": "Spin at the highest speed before drying: wetter clothes are what makes the dryer expensive.",
         "it": "Centrifuga al massimo prima di asciugare: sono i panni bagnati a far costare l'asciugatrice.",
         "es": "Centrifuga al máximo antes de secar: la ropa mojada es lo que encarece la secadora.",
         "ca": "Centrifuga al màxim abans d'assecar: la roba molla és el que encareix l'assecadora."},
        {"en": "Clean the lint filter after every cycle: a clogged one can add up to 30% to each load.",
         "it": "Pulisci il filtro dei pelucchi dopo ogni ciclo: se è intasato ogni carico costa fino al 30% in più.",
         "es": "Limpia el filtro de pelusa tras cada ciclo: si está obstruido cada carga cuesta hasta un 30% más.",
         "ca": "Neteja el filtre de borrissol després de cada cicle: si està obstruït cada càrrega costa fins a un 30% més."},
    ],
    "dishwasher": [
        {"en": "Use the eco programme and skip the pre-rinse: scraping the plates is enough.",
         "it": "Usa il programma eco e non sciacquare prima: basta togliere i residui dai piatti.",
         "es": "Usa el programa eco y no aclares antes: basta con retirar los restos de los platos.",
         "ca": "Fes servir el programa eco i no esbandeixis abans: n'hi ha prou amb treure les restes."},
        {"en": "Clean the dishwasher filter every two weeks: water flows better and dishes come out cleaner.",
         "it": "Pulisci il filtro della lavastoviglie ogni due settimane: l'acqua scorre meglio e i piatti escono più puliti.",
         "es": "Limpia el filtro del lavavajillas cada dos semanas: el agua circula mejor y la vajilla sale más limpia.",
         "ca": "Neteja el filtre del rentaplats cada dues setmanes: l'aigua circula millor i la vaixella surt més neta."},
    ],
    "refrigerator": [
        {"en": "Keep the fridge at 4 °C and the freezer at −18 °C: colder only wastes energy.",
         "it": "Tieni il frigo a 4 °C e il freezer a −18 °C: più freddo spreca solo energia.",
         "es": "Mantén la nevera a 4 °C y el congelador a −18 °C: más frío solo gasta energía.",
         "ca": "Mantén la nevera a 4 °C i el congelador a −18 °C: més fred només gasta energia."},
        {"en": "Leave a few centimetres behind the fridge and dust the coil: it cools with less effort.",
         "it": "Lascia qualche centimetro dietro il frigo e spolvera la serpentina: raffredda con meno sforzo.",
         "es": "Deja unos centímetros detrás de la nevera y quita el polvo del serpentín: enfría con menos esfuerzo.",
         "ca": "Deixa uns centímetres darrere la nevera i treu la pols del serpentí: refreda amb menys esforç."},
    ],
    "oven": [
        {"en": "Switch the oven off 10 minutes early: the heat inside finishes the cooking for free.",
         "it": "Spegni il forno 10 minuti prima: il calore rimasto finisce la cottura gratis.",
         "es": "Apaga el horno 10 minutos antes: el calor de dentro termina la cocción gratis.",
         "ca": "Apaga el forn 10 minuts abans: la calor de dins acaba la cocció gratis."},
        {"en": "Keep the oven door closed: every opening loses about 20 °C.",
         "it": "Tieni chiuso lo sportello del forno: ogni apertura fa perdere circa 20 °C.",
         "es": "Mantén cerrada la puerta del horno: cada vez que la abres pierde unos 20 °C.",
         "ca": "Mantén tancada la porta del forn: cada vegada que l'obres perd uns 20 °C."},
    ],
    "hob": [
        {"en": "Put a lid on the pan: water boils faster and the hob uses less energy.",
         "it": "Metti il coperchio: l'acqua bolle prima e il piano cottura consuma meno.",
         "es": "Pon la tapa: el agua hierve antes y la placa gasta menos.",
         "ca": "Posa la tapa: l'aigua bull abans i la placa gasta menys."},
        {"en": "Match the pan to the zone: a small pan on a big zone wastes heat.",
         "it": "Usa una pentola grande quanto la zona: una pentola piccola su una zona grande spreca calore.",
         "es": "Usa una olla del tamaño de la zona: una olla pequeña en una zona grande desperdicia calor.",
         "ca": "Fes servir una olla de la mida de la zona: una olla petita en una zona gran malbarata calor."},
    ],
    "microwave": [
        {"en": "Reheat small portions in the microwave instead of the oven: it uses a fraction of the energy.",
         "it": "Riscalda le porzioni piccole nel microonde invece che nel forno: consuma una frazione dell'energia.",
         "es": "Recalienta las raciones pequeñas en el microondas en vez del horno: gasta una fracción de la energía.",
         "ca": "Escalfa les racions petites al microones en lloc del forn: gasta una fracció de l'energia."},
        {"en": "Cover the food in the microwave: it heats evenly and faster.",
         "it": "Copri il cibo nel microonde: si scalda in modo uniforme e più in fretta.",
         "es": "Tapa la comida en el microondas: se calienta de forma uniforme y más rápido.",
         "ca": "Tapa el menjar al microones: s'escalfa de manera uniforme i més de pressa."},
    ],
    "coffee machine": [
        {"en": "Descale the coffee machine every month: limescale makes it heat longer.",
         "it": "Decalcifica la macchina del caffè ogni mese: il calcare la fa scaldare più a lungo.",
         "es": "Descalcifica la cafetera cada mes: la cal hace que caliente durante más tiempo.",
         "ca": "Descalcifica la cafetera cada mes: la calç fa que escalfi durant més temps."},
        {"en": "Turn on the auto-off of the coffee machine: keeping it warm all day wastes energy.",
         "it": "Attiva lo spegnimento automatico della macchina del caffè: tenerla calda tutto il giorno spreca energia.",
         "es": "Activa el apagado automático de la cafetera: mantenerla caliente todo el día gasta energía.",
         "ca": "Activa l'apagada automàtica de la cafetera: mantenir-la calenta tot el dia gasta energia."},
    ],
    "general": [
        {"en": "Unplug chargers and devices on standby: together they can be 10% of the bill.",
         "it": "Stacca caricabatterie e apparecchi in standby: insieme possono valere il 10% della bolletta.",
         "es": "Desenchufa cargadores y aparatos en espera: juntos pueden ser el 10% de la factura.",
         "ca": "Desendolla carregadors i aparells en espera: junts poden ser el 10% de la factura."},
        {"en": "Register your appliances in the Profile: tips and the best times to use them will be about yours.",
         "it": "Registra i tuoi elettrodomestici nel Profilo: tip e orari migliori riguarderanno i tuoi.",
         "es": "Registra tus electrodomésticos en el Perfil: los consejos y las mejores horas serán sobre los tuyos.",
         "ca": "Registra els teus electrodomèstics al Perfil: els consells i les millors hores seran sobre els teus."},
        {"en": "Run the big appliances in the cheap hours: the same wash can cost half.",
         "it": "Usa i grandi elettrodomestici nelle ore economiche: lo stesso lavaggio può costare la metà.",
         "es": "Usa los electrodomésticos grandes en las horas baratas: el mismo lavado puede costar la mitad.",
         "ca": "Fes servir els electrodomèstics grans a les hores barates: el mateix rentat pot costar la meitat."},
    ],
}

TEXTS: dict[str, dict[str, str]] = {
    # "{Appliance} · tip" avoids the article and the gender of the appliance in it/es/ca.
    "tip_title": {"en": "{appliance} · tip", "it": "{appliance} · consiglio",
                  "es": "{appliance} · consejo", "ca": "{appliance} · consell"},
    "tip_title_general": {"en": "Today's energy tip", "it": "Il consiglio di oggi",
                          "es": "El consejo de hoy", "ca": "El consell d'avui"},
    "energy_cheap_title": {"en": "Electricity is cheap now", "it": "Ora l'elettricità costa poco",
                           "es": "Ahora la luz es barata", "ca": "Ara la llum és barata"},
    "energy_cheap_body": {"en": "Good time for the {appliances}: cheap until {until}.",
                          "it": "È il momento per {appliances}: economica fino alle {until}.",
                          "es": "Buen momento para {appliances}: barata hasta las {until}.",
                          "ca": "Bon moment per a {appliances}: barata fins a les {until}."},
    "energy_wait_title": {"en": "Wait for the cheap hours", "it": "Aspetta le ore economiche",
                          "es": "Espera a las horas baratas", "ca": "Espera les hores barates"},
    "energy_wait_body": {"en": "{band} until {now_until}. Start the {appliances} at {start}{price}.",
                         "it": "{band} fino alle {now_until}. Avvia {appliances} alle {start}{price}.",
                         "es": "{band} hasta las {now_until}. Pon {appliances} a las {start}{price}.",
                         "ca": "{band} fins a les {now_until}. Engega {appliances} a les {start}{price}."},
    "energy_price": {"en": " ({price} €/kWh)", "it": " ({price} €/kWh)", "es": " ({price} €/kWh)", "ca": " ({price} €/kWh)"},
    "and": {"en": " and ", "it": " e ", "es": " y ", "ca": " i "},
    "band_peak": {"en": "Expensive now", "it": "Ora costa tanto", "es": "Ahora es cara", "ca": "Ara és cara"},
    "band_mid": {"en": "Mid price now", "it": "Ora prezzo medio", "es": "Ahora precio medio", "ca": "Ara preu mitjà"},
    "parcel_ready_title": {"en": "Your parcel is ready to collect", "it": "Il tuo pacco è pronto per il ritiro",
                           "es": "Tu paquete está listo para recoger", "ca": "El teu paquet és a punt per recollir"},
    "parcel_ready_body": {"en": "{item}: show the QR or the code in the order.",
                          "it": "{item}: mostra il QR o il codice nell'ordine.",
                          "es": "{item}: muestra el QR o el código del pedido.",
                          "ca": "{item}: mostra el QR o el codi de la comanda."},
    "sale_paid_title": {"en": "Sold: {item}", "it": "Venduto: {item}", "es": "Vendido: {item}", "ca": "Venut: {item}"},
    "sale_available_title": {"en": "Money available: {amount}", "it": "Soldi disponibili: {amount}",
                             "es": "Dinero disponible: {amount}", "ca": "Diners disponibles: {amount}"},
    "sale_available_body": {"en": "{item} was delivered: you can withdraw it in Payouts.",
                            "it": "{item} è stato consegnato: puoi prelevarli in Pagamenti.",
                            "es": "{item} se ha entregado: puedes retirarlo en Cobros.",
                            "ca": "{item} s'ha lliurat: pots retirar-ho a Cobraments."},
    "sponsored_title": {"en": "Sponsored", "it": "Sponsorizzato", "es": "Patrocinado", "ca": "Patrocinat"},
    "sponsored_for_appliance": {"en": "For your {appliance}: {product}, {price}",
                                "it": "Per il tuo elettrodomestico ({appliance}): {product}, {price}",
                                "es": "Para tu electrodoméstico ({appliance}): {product}, {price}",
                                "ca": "Per al teu electrodomèstic ({appliance}): {product}, {price}"},
    "sponsored_for_search": {"en": "You searched “{query}”: {product}, {price}",
                             "it": "Hai cercato “{query}”: {product}, {price}",
                             "es": "Has buscado “{query}”: {product}, {price}",
                             "ca": "Has cercat “{query}”: {product}, {price}"},
    "sponsored_generic": {"en": "{product} from {partner}, {price}", "it": "{product} di {partner}, {price}",
                          "es": "{product} de {partner}, {price}", "ca": "{product} de {partner}, {price}"},
}


def text(key: str, language: str, **values: Any) -> str:
    """TEXTS[key] in [language] (English when missing), with the values filled in."""
    entry = TEXTS[key]
    return (entry.get(language) or entry["en"]).format(**values)


def appliance_name(category: str, language: str) -> str:
    names = APPLIANCE_NAMES.get(category, {})
    return names.get(language) or names.get("en") or category


def joined(items: list[str], language: str) -> str:
    """["a", "b", "c"] -> "a, b and c" in [language]."""
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + text("and", language) + items[-1]
