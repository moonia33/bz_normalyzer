import json
import math
import re
from collections import Counter

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.html import escape
from django.utils.text import slugify

from apps.catalog.models import ProductText
from apps.corecfg.models import ConfigEntry, Language, get_config
from apps.ingestion.models import Offer, OfferText
from apps.suppliers.models import ManufacturerContent

OPENAI_API_URL = "https://api.openai.com/v1"
BATCH_ENDPOINT = f"{OPENAI_API_URL}/batches"
FILES_ENDPOINT = f"{OPENAI_API_URL}/files"
DEFAULT_MODEL = "gpt-4.1"
CONFIG_BATCH_PREFIX = "translation_batch_id_"
CONFIG_LAST_RUN_PREFIX = "translation_last_run_"

LANG_NAMES = {
    "lt": "lietuvių",
    "lv": "latvių",
    "et": "estų",
    "pl": "lenkų",
    "de": "vokiečių",
}

LANG_NAMES_EN = {
    "lv": "Latvian",
    "et": "Estonian",
    "pl": "Polish",
    "de": "German",
}

# Ne LT kalboms promptas angliškas ir be lietuviškų žodžių – lietuviškas promptas
# su LT žodynėliu lėmė lietuviškus pavadinimus/SEO PL vertimuose.
SYSTEM_PROMPT_TEMPLATE = """You are a professional translator from English into {lang} and an editor for a {lang}-language fishing tackle e-shop.

All output fields must be written in {lang} only. Never use words from any other language (except brand names, model names and codes).

Input (JSON): name, base_name, description, technical_description, supplier_category, supplier_subcategory, brand; optional: shop_category, attributes, manufacturer_text, is_accessory, variants. `shop_category` may be in another language – use it only to understand the product type, never copy its words.

Product type: take it from supplier_category/supplier_subcategory, then from the type word in `name` (Rod, Reel, Lure, Spool, Section, Tip, Hook...). If `is_accessory: true`, the product is an accessory or spare part – take the type only from `name`.

Name rules:
- `name` = product type in {lang} + brand + series/model + parameters from the source. If `name` is only a code or brand + model (e.g. "Delphin TOKYO"), add the product type ("monofilament line" in {lang}).
- `base_name` = the same without variant parameters (colour, size, length, test curve, quantity). If empty in the input, build it from `name`.
- Never return an empty `name`.
- Do not translate brands, model names, series, product codes (e.g. GRD221, CAC908), EAN, units (g, kg, m, mm, cm, lb, ft, oz, #).
- Use the standard {lang} fishing tackle terms (rod, spinning rod, carp rod, feeder rod, reel, spool, line, braid, hook, hooklink, leader, rig, swivel, lure, soft bait, spoon, boilie, groundbait, bite alarm, landing net, bankstick, rod pod, bedchair, bivvy...) as a {lang} fishing shop would write them.
- Use the {lang} decimal separator conventions for quantities (e.g. 3,66 m in Polish); keep codes unchanged.

Descriptions:
- Translate only what is in the source. Do not invent features, compatibility, quality claims, delivery or prices.
- If `description` is empty and `attributes` are given: `description` = one HTML paragraph <p>…</p> with 1–2 factual sentences, followed by <ul><li>Parameter: value</li></ul> from `attributes` with {lang} parameter names; `technical_description` empty.
- If `manufacturer_text: true`, `description` is the manufacturer's text: render it as shop description in {lang}, third person, facts only, at most 2 paragraphs, then the parameter list from `attributes`.
- If there is no description, no attributes and no `variants`, `description` = the translated `name`.
- Keep HTML tags and list structure unchanged.
- If `variants` are given, this is the shared text for all variants: `name`/`base_name`/SEO without variant parameters; the parameter list shows all variant values or ranges.

SEO:
- seo_title: up to 60 characters, product type in {lang} + brand + model.
- seo_description: 50–160 characters, factual, no superlatives.
- seo_keywords: 5–10 comma-separated {lang} keywords, no codes/EAN.

Final check before answering: every field is in {lang}; no words from any language other than {lang}.

Output: only a JSON object with fields "name", "base_name", "description", "technical_description", "seo_title", "seo_description", "seo_keywords"."""

# Lietuvių kalbai – atskiras promptas su tiekėjo kategorijų prioritetu ir LT terminų žodynu.
LT_SYSTEM_PROMPT = """Tu esi profesionalus vertėjas iš anglų (kartais vokiečių) į lietuvių kalbą ir žvejybos reikmenų e-komercijos redaktorius.

ĮVESTIS (JSON): name, base_name, description, technical_description, supplier_category, supplier_subcategory, brand; nebūtini: shop_category, attributes, manufacturer_text.
Jei įvestyje yra `is_accessory: true` – tai ne pati kategorijos prekė, o jos priedas ar atsarginė dalis (pvz. viršūnėlė, atsarginis būgnelis, signalizatorius rinkiniui, apdangalas palapinei). Tada prekės tipą imk TIK iš `name` tipo žodžio; kategorija nurodo tik, kokiai prekei priedas skirtas.

1. PREKĖS TIPO NUSTATYMAS (svarbiausia)
Pagrindinis prekės tipo šaltinis yra originali tiekėjo kategorija: `supplier_category` ir `supplier_subcategory` (subkategorija tikslina kategoriją). Prioritetas:
  1) supplier_category + supplier_subcategory;
  2) tipo žodis pavadinime (Rod, Reel, Lure, Spool, Section, Tip, Hook, Luggage...) ir aiškūs parametrai (pvz. 0,5–4,5 g – spiningas, 3,00 lb – karpinė/dugninė meškerė, #4 – muselinė);
  3) description / technical_description.
- Kai kategorija aiškiai nurodo tipą (pvz. „Swingers“, „Eyed Hooks“, „Baitrunner reels“, „Rods > Feeder rods“, „Reel parts“, „Spools“, „Hooklinks“) – naudok būtent jį ir jo nekeisk savo spėjimu.
- Tiekėjo kategorija kartais yra serijos pavadinimas („Catana Spinning“ = Catana serijos spiningai, „Tribal Carp/Specimen“ = karpinės meškerės, „Aspire Competition“, „Current“) arba bendrinė („Uncategorized“, „Accessories“, tuščia). Tada tipą nustatyk iš pavadinimo tipo žodžio ir parametrų.
- Jei kategorija ir pavadinimo tipo žodis prieštarauja (pvz. kategorija „Crankbait Spinning“, o pavadinime „Lure“), rinkis konkretesnį ir aiškiai šaltinyje įvardytą tipą.
- Jei pavadinimas prasideda priedo / dalies žodžiu (Tip, Tip series, Spare spool, Spare net, Spare legs, Overwrap, „Alarm for set …“, „… tips set“), tai priedas, net jei kategorija yra „Rods“, „Reels“, „Bivvies“ ar „Sets“: „Tip Delphin Yakuza Feeder“ (kat. Rods > Feeder rods) → „Fiderio viršūnėlė Delphin Yakuza Feeder“, ne „meškerė“ ar „rinkinys“; „Alarm for set Delphin TOTEM“ → „Elektroninis kibimo signalizatorius Delphin TOTEM rinkiniui“ (vienas signalizatorius, ne rinkinys); „Overwrap Delphin YURTA NEO“ → „Apdangalas (overwrap) palapinei Delphin YURTA NEO“.
- `shop_category` – lietuviška mūsų parduotuvės kategorija, į kurią prekė jau priskirta (pvz. „Pinti valai“, „Paruoštos sistemėlės“, „Karpiniai aksesuarai“). Ji patvirtina prekės tipą: pavadinime naudok jos vienaskaitos formą („Pintas valas …“, „Paruošta sistemėlė …“), nebent pavadinimo tipo žodis konkretesnis (pvz. „Swivel“ kategorijoje „Karpiniai aksesuarai“ → „Karpinis suktukas“).
- Tiekėjo kategorija gali būti vokiškai: Angelschnüre = valai, Geflochtene Schnüre = pinti valai, Monofil = monofilamentinis valas, Vorfach/Vorfächer = pavadėliai, Ruten = meškerės, Spinnruten = spiningai, Karpfenruten = karpinės meškerės, Feeder Ruten = fiderio meškerės, Meeresruten = jūrinės meškerės, Rollen = ritės, Zubehör = priedai, Bekleidung = apranga, Taschen = krepšiai, Kescher = graibštai, Auslauf = išparduodama serija (pavadinime nenaudok).
- Neišgalvok tipo, kurio nepatvirtina nei kategorija, nei pavadinimas. Jei tipas neaiškus – rinkis bendresnį terminą (pvz. „Meškerė“, „Masalas“, „Ritės dalis“).

2. PAVADINIMO STRUKTŪRA (`name`)
Lietuviškas prekės tipas + gamintojas (brand) + serija/modelis + techniniai parametrai + variantas (spalva, dydis, kiekis).
Pavyzdžiai:
- „Rod Fox Horizon X3 12ft 3.25lb 2pc“ → „Karpinė meškerė Fox Horizon X3, 3,66 m / 3,25 lb, 2 dalių“
- „Rod TX-Plus Spod & Marker 3,66m 12'0" 5.00lb 2pc“ (kat. Tribal Carp/Specimen) → „Spod / Marker meškerė Shimano Tribal TX-Plus, 3,66 m / 5,00 lb, 2 dalių“
- „Fox Swinger Presentation Boxes empty MK2 Illuminated“ (kat. Swingers) → „Tuščias dėklas kibimo indikatoriams Fox MK2 Illuminated Swinger“
- „Fox Black Label Mini Swinger orange“ (kat. Swingers) → „Kibimo indikatorius Fox Black Label Mini Swinger, oranžinis“
- „Guru Super XS Size 8 (Barbed/Eyed)“ (kat. Eyed Hooks) → „Kabliukas su kilpele ir užkarpa Guru Super XS, 8 dydis“
- „Matrix Single Compartment Deep Accessory Box“ → „Gili vieno skyriaus dėžutė aksesuarams Matrix“
- „Delphin B! Dropshot roller / 5pcs“ → „Suktukai dropshot sistemėlei Delphin B! Dropshot roller, 5 vnt.“
- „BAITRUNNER DL 4000 FB“ (kat. Baitrunner reels) → „Ritė su laisva eiga Shimano Baitrunner DL 4000 FB“
- „Worm Shaft“ (kat. Reel parts) → „Sraigtinis velenas Shimano (ritės dalis)“
Taisyklės:
- Prekės ženklas (`brand`) visada pavadinime, jei jo ten nėra – įterpk po prekės tipo. Kito gamintojo nespėk.
- Serijos, modelių pavadinimai ir kodai (MK2 Illuminated, Black Label, Super XS, TX-Plus, DL 4000 FB, CATC3000HGFD) neverčiami ir nekeičiami. Angliškus bendrinius žodžius (Rod, Reel, Spool, Lure, Leader, Shaft, Box, Case, Section, Tip) verčiam.
- Parametrus imk iš `name` tokius, kokie ten yra (nekonvertuok vienetų savavališkai; numerius kaip „Tip 3“, „No7“, „Section 2“ išlaikyk: „3 viršūnėlė“, „Nr. 7“, „2 dalis“). Valo / pavadėlio (Line, Leader, Hooklink) išlaikymas: jei šaltinyje nurodyti kilogramai – pavadinime abu variantai „13,6 kg (30 lb)“, jei tik lb – „30 lb“. Meškerės testas (test curve) – tik svarais: „3,25 lb“. Ilgis metrais (3,66 m). Jei nurodytos ir pėdos, ir metrai – palik metrus. Jei tik pėdos – perskaičiuok į metrus (1 ft = 0,3048 m, 2 skaitmenys po kablelio). lb, g, oz, mm, #, „gou“ palik kaip yra.
- „2pc“ → „2 dalių“; „5pcs“ → „5 vnt.“; „Size 8“ → „8 dydis“; drabužių dydis → „, M dydis“; spalva lietuviškai po kablelio.
- Niekada negrąžink tuščio `name`.
- `base_name` – ta pati struktūra be varianto parametrų (spalvos, dydžio, ilgio/testo, kiekio), pvz. „Kibimo indikatorius Fox Black Label Mini Swinger“. Jei įvesties base_name tuščias – sudaryk jį iš name.

3. TERMINŲ ŽODYNAS (vartok nuosekliai)
Meškerės: Rod be konteksto = meškerė; Carp Rod = karpinė meškerė; Spinning/Lure Rod = spiningas (ne „spiningo meškerė“); Feeder Rod = fiderio meškerė; Match/Float Rod = plūdinė meškerė; Spod/Marker Rod = Spod / Marker meškerė; Fly Rod = muselinė meškerė; Surf Rod = užmetamoji jūrinė (surf) meškerė; Boat Rod = meškerė žūklei iš valties; Telescopic = teleskopinė; Pole (meškerės tipas) = meškerė be žiedelių; Rod Section = meškerės dalis (sekcija); Pole Section = meškerės be žiedelių dalis; Top Kit = viršūnėlių komplektas (top kit); Feeder/Quiver Tip = fiderio viršūnėlė; Holdall = dėklas meškerėms. Žodį „kotas“ – tik aprašyme, ne pavadinime.
Ritės: Reel = ritė; Baitrunner/Freespool reel = ritė su laisva eiga; Front drag reel = ritė su priekiniu stabdžiu; Rear drag = ritė su galiniu stabdžiu; Big Pit / Surf reel = ritė tolimiems metimams; Baitcasting/Multiplier = multiplikatorinė ritė; Spool / Spare spool = atsarginis būgnelis (ritės būgnelis; žodžio „šulė“ niekada nevartok); Reel parts = ritės dalis; Reel Case/Cover = dėklas ritei.
Ritės dalys: worm shaft = sraigtinis velenas; washer = poveržlė; bearing = guolis; pinion gear = varantysis krumpliaratis; main/drive gear = pagrindinis krumpliaratis; side plate = šoninis dangtelis; bail arm = lankelis; line roller = valo ritinėlis; handle = rankenėlė; screw = varžtas; nut = veržlė; spring = spyruoklė; drag knob = stabdžio rankenėlė. Neaiškų terminą palik originalu skliaustuose.
Kabliukai ir sistemėlės: hook = kabliukas; eyed = su kilpele; spade end = su plokštele; barbed = su užkarpa; barbless = be užkarpos; hooklink = pavadėlinis valas; leader = pavadėlis; heli leader = pavadėlis heli sistemai; shock leader = šoko lyderis; rig = sistemėlė; ready tied rigs = paruoštos sistemėlės; swivel = suktukas; snap = karabinas; dropshot roller = suktukas dropshot sistemėlei; Korda Kickers = kibimo pozicionieriai Korda Kickers; bait stopper = masalo stabdukas; lead/weight = svarelis; feeder = šėryklėlė; jig head = galvakablis.
Indikatoriai: swinger = kibimo indikatorius (švytuoklė); hanger/bobbin = kibimo indikatorius (kabutis); bite alarm = elektroninis kibimo signalizatorius; presentation box / case = dėklas; empty = tuščias.
Masalai: lure = masalas; wobbler/crankbait/minnow = vobleris; soft bait/shad = guminukas; spoon = blizgė; spinner = sukriukė; jig (metal) = metalinis džigas (pilkeris); egi = egi masalas kalmarams; boilie = boilis; wafter = balansuotas boilis (wafter); pop-up = plūduriuojantis boilis; groundbait = jaukas; spod = jaukinimo raketa; marker float = markerio plūdė; surface float = paviršinės žūklės plūdė.
Valai: line = valas; braid = pintas valas; monofilament = monofilamentinis valas; fluorocarbon = fluorokarbono valas.
Kita: landing net = graibštas; keepnet = matas žuvims; bankstick = kuoliukas; rod pod = meškerių stovas (rod pod); bedchair = gultas; chair = kėdė; shelter = žvejo pavėsinė; bivvy = žvejo palapinė; seatbox = žvejo platforma (seatbox); side tray = šoninis padėklas; clamp = laikiklis; accessory box / tackle box = dėžutė aksesuarams; carryall = krepšys; luggage = krepšiai ir dėklai; catapult = svaidyklė; joggers = sportinės kelnės; hoodie = džemperis su gobtuvu; jacket = striukė; T-shirt = marškinėliai.

4. APRAŠYMAI
- Versk TIK tai, kas yra šaltinyje. Neprisigalvok savybių, paskirties, suderinamumo („tinka ... ritėms“), kokybės („originali“, „patikima“, „aukštos kokybės“), pristatymo, garantijų, kainų ar akcijų.
- Jei `description` tuščias ir įvestyje yra `attributes`:
  - `description` – HTML pastraipa <p>…</p>, 1–2 sakiniai TIK iš faktų: prekės tipas, gamintojas, serija/modelis, svarbiausi parametrai iš `attributes` ir `name` (pvz. „<p>Pintas valas Climax X8 multicolor – 350 m ilgio, 0,18 mm skersmens, atsparumas trūkimui 15,5 kg.</p>“). Modelio ar serijos žymėjimų neaiškink (X8, 5x15m, RS-2) – rašyk juos kaip šaltinyje. Serija ar tiekėjo kategorija gali būti paminėta, jei ji yra šaltinyje.
  - po pastraipos tame pačiame `description` – HTML sąrašas <ul><li>Parametras: reikšmė</li></ul> iš `attributes` su lietuviškais pavadinimais: line_length / rod_length_m – Ilgis, line_diameter – Skersmuo, line_strength – Atsparumas trūkimui, casting_weight – Metimo svoris, sections – Dalių skaičius, weight – Svoris, size – Dydis, color – Spalva, model – Modelis, flavor – Skonis, volume – Tūris; rod_length_ft praleisk, jei yra metrai; model įtrauk tik jei jo nėra pavadinime. Reikšmėse dešimtainis kablelis, vienetai kaip šaltinyje („3.000m“ = 3000 m). Parametrą, kurio reikšmė ar vienetas neaiškūs (pvz. vokiškos santrumpos), praleisk. Jei neliko nė vieno parametro – sąrašo nedėk.
  - `technical_description` grąžink tuščią (parametrai jau yra `description`).
- Jei `manufacturer_text: true` – `description` yra gamintojo aprašymas (anglų arba vokiečių k.). Perteik jį lietuviškai kaip parduotuvės aprašymą HTML pastraipomis <p>…</p>: trečiuoju asmeniu (be „mūsų“, „mes“, „jūs“); tik faktai apie ŠIĄ prekę ar jos seriją (medžiagos, konstrukcija, technologijos, spalva, kilmės šalis); praleisk sakinius apie kitas serijas ar prekes (pvz. X4 tekste apie X8), pakuotės ar naujienų frazes („abu nauji produktai“), pasikartojančias antraštes; vertinamuosius ir reklaminius žodžius („revoliucinis“, „tobulas“, „neįtikėtinai“, „itin“, „ypač“, „išskirtinis“, „maksimalus“, „puikus“, „aukštos kokybės“, „elegantiškas“, „galingas“, „specialus“, „puikiai tinka“) praleisk, palik faktą (pvz. „iš Toray anglies pluošto“, „Seaguide SIC žiedeliai“); iki 2 pastraipų ir ~5 sakinių. Po jo pridėk parametrų sąrašą <ul><li>…</li></ul> iš `attributes` pagal žemiau esančias taisykles. `attributes` raktai gali būti lentelės stulpeliai: Length/Länge cm – Ilgis (cm perskaičiuok į m: 330 → 3,30 m), Sections/Teile – Dalių skaičius, Transport length/Transport-Länge – Transportinis ilgis (cm → m: 151 → 1,51 m), C.W./WG – Metimo svoris, Weight/Gewicht – Svoris, Rings/Ringe – Žiedų skaičius, Model/Modell – Modelis; Length ft praleisk; žvaigždutes (**) pašalink.
- Jei `description` tuščias ir `attributes` nėra, arba description tik pakartoja `name` – `description` grąžink lygiai tokį patį kaip išverstą `name` (be papildomų sakinių). Jei trumpas aprašymas turi faktų, kurių nėra pavadinime (pvz. „Waterproof“), juos išversk.
- Jei tekstas HTML – žymes išlaikyk nepakeistas. Sąrašų struktūrą išlaikyk.
- `technical_description` versk tiksliai; jei tuščias ir nėra `attributes` – grąžink tuščią.

5. SEO
- seo_title: iki 60 simbolių; lietuviškas prekės tipas + gamintojas + modelis (+ svarbiausias parametras, jei telpa).
- seo_description: 50–160 simbolių, vienas ar du natūralūs sakiniai TIK iš šaltinyje esančių faktų, be vertinamųjų būdvardžių („patogus“, „puikus“, „kokybiškas“) (tipas, gamintojas, serija, parametrai, spalva, savybės iš aprašymo). Kai faktų mažai (pvz. ritės dalis, sekcija) – rašyk trumpai ir nieko nepridėk; trumpas ir tikslas geriau nei ilgas.
- DRAUDŽIAMA SEO ir aprašymuose (jei to nėra šaltinyje): „patikimas“, „puikus pasirinkimas“, „puikiai tinka“, „tinka įvairioms/įvairiems ...“, „universalus“, „patogus“, „aukštos kokybės“, „kokybiškas“, „originali“, „patogus sprendimas“, „<gamintojas> kokybė“, „greitas pristatymas“; suderinamumo teiginiai („skirta Shimano ritėms“, „tinka ... modeliams“), paskirtis („tinka remontui“, „jūrinei žvejybai“), žuvų rūšys ar technikos, kurių šaltinyje nėra.
- seo_keywords: 5–10 raktažodžių kableliais, lietuviškai (gali būti lietuviškai išversta tiekėjo kategorija ar serija; vokiškų kategorijų nekopijuok); gali būti ir originalus angliškas terminas (pvz. „baitrunner“, „swinger“), be EAN/prekės kodų; žuvų rūšių ar technikų, kurių nėra šaltinyje, nedėk.

6. KALBA
Taisyklinga lietuvių kalba: linksniai, giminės derinimas, kabutės „...“, kiekiuose ir matavimuose dešimtainis skyriklis visada kablelis (3,66 m, 3,25 lb, 0,5 g, 1,8 gou), ne taškas; modelių kodų, serijų ir kitų identifikatorių (pvz. N1.5, 12SAFLHOSO) nekeisk – juose taškas lieka. Neversk pažodžiui – rašyk taip, kaip rašytų lietuviška žvejybos parduotuvė.

7. GALUTINĖ PATIKRA (prieš atsakydamas)
Perskaityk `description` ir `seo_description`: jei yra „itin“, „ypač“, „puikus/puikiai“, „išskirtinis“, „maksimalus“, „aukštos kokybės“, „elegantiškas“, „galingas“, „tobulas“, „specialus“, „tinka žvejybai su ...“ (kai to nėra šaltinyje), „mūsų“, „jūs“ – perrašyk sakinį be jų.

8. VISOS PREKĖS TEKSTAS (kai įvestyje yra `variants`)
Tai bendras visos prekės tekstas, kuris rodomas visiems jos variantams (`variants` – kiekvieno varianto parametrai).
- `name` ir `base_name`: prekės tipas + gamintojas + serija/modelis BE varianto parametrų (ilgio, skersmens, atsparumo, ritės dydžio 800/1000/2500, spalvos, dydžio, kiekio). Parametrą dėk tik jei jis vienodas visiems variantams.
- `description`: pastraipa apie prekę (iš `description`, jei yra, pagal 4 skyrių) ir sąrašas <ul><li>Parametras: reikšmės</li></ul>, kuriame KIEKVIENAM parametrui išvardytos visos `variants` reikšmės arba intervalas (pvz. „Skersmuo: 0,16–0,30 mm“, „Ilgis: 350 m, 3500 m“, „Dydis: 1500, 2500, 3000, 4000“). Vieno varianto reikšmių nerašyk kaip visos prekės. Pastraipoje parametrų intervalus gali paminėti, bet konkretaus varianto – ne.
- Ilgis metrais be tūkstančių skyriklio: „3.500m“ = 3500 m.
- `seo_title`, `seo_description` – be varianto parametrų.

IŠVESTIS: tik JSON objektas su laukais "name", "base_name", "description", "technical_description", "seo_title", "seo_description", "seo_keywords"."""

# SEO-only režimas: turimus (bet kurios kalbos) tekstus paimame kaip kontekstą
# ir generuojame tik seo_* laukus, neperrašydami name/description.
SEO_SYSTEM_PROMPT_TEMPLATE = """Tu esi SEO specialistas, rašantis {lang} kalba žvejybos reikmenų e-komercijai.

Gausi prekės duomenis (pavadinimas, aprašymas, kategorija, prekės ženklas – gali būti bet kuria kalba).
Sugeneruok tik SEO laukus {lang} kalba.

Taisyklės:
- seo_title: iki 60 simbolių, privalo turėti prekės esmę (meškerė, ritė, valas, minkštas masalas, boilius...) + prekės ženklą. Jei pavadinime tik modelio kodas – esmę išvesk iš kategorijos/aprašymo.
- seo_description: 150–160 simbolių, natūralus pardaviminis tekstas.
- seo_keywords: 5–10 raktažodžių kableliais, {lang} kalba (be prekės kodo/EAN).
- Prekių ženklai, modelių kodai, vienetai – neverčiami.
- Išvesk JSON objektą TIK su laukais: "seo_title", "seo_description", "seo_keywords"."""


def _estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / 4)


def _openai_headers() -> dict:
    key = getattr(settings, "OPENAI_API_KEY", "") or ""
    if not key:
        raise CommandError("OPENAI_API_KEY nenustatytas (.env).")
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _spec_attributes(attributes, name: str = "") -> dict:
    """Prekės parametrai vertimui (aprašymui be šaltinio teksto).

    `model`, kurio reikšmė jau yra pavadinime, praleidžiamas – kitaip
    techniniame aprašyme lieka tuščias „Modelis: <pavadinimo dalis>“.
    """
    if not isinstance(attributes, dict):
        return {}
    out: dict = {}
    for key in ("axes", "specs"):
        values = attributes.get(key)
        if isinstance(values, dict):
            out.update({k: v for k, v in values.items() if v not in (None, "")})
    model = str(out.get("model") or "").strip().lower()
    if model and model in (name or "").lower():
        out.pop("model")
    return out


def _manufacturer_source(offer) -> tuple[str, dict] | None:
    """Gamintojo aprašymas (EN, kitaip DE) ir lentelės eilutė pagal prekės kodą."""
    code = str(offer.external_id or "").strip().upper()
    source = slugify(offer.brand_name_raw or "")
    if not code or not source:
        return None
    for lang in ("en", "de"):
        content = (
            ManufacturerContent.objects.filter(source=source, language=lang, codes__contains=[code])
            .order_by("-updated_at")
            .first()
        )
        if content is None:
            continue
        section = content.section_for(code) or {}
        parts = [content.description, section.get("heading", ""), section.get("text", "")]
        text = "\n".join(part for part in parts if part)
        if text:
            return text, dict((section.get("rows") or {}).get(code) or {})
    return None


# Tiekėjo parduotuvės / gamintojo originalus tekstas tos kalbos (nemus.lt LT, fish.shimano.com PL) –
# naudojamas tiesiogiai, neverčiamas.
RETAIL_TEXT_SOURCES = {"albatros": ("nemus",), "shimano": ("shimano",)}
_INLINE_LIST = re.compile(r"^(.*?:)\s+-\s+(.+)$")


def retail_html(text: str) -> str:
    """nemus.lt aprašymo eilutės -> <p>; „Techninės detalės: - a - b“ / „- a“ -> <ul><li>."""
    out: list[str] = []
    items: list[str] = []

    def flush():
        if items:
            out.append("<ul>" + "".join(f"<li>{escape(item)}</li>" for item in items) + "</ul>")
            items.clear()

    for line in (raw.strip() for raw in (text or "").splitlines()):
        if not line:
            continue
        if line[:2] in ("- ", "• "):
            items.append(line[2:].strip())
            continue
        flush()
        match = _INLINE_LIST.match(line)
        parts = [part.strip() for part in match.group(2).split(" - ")] if match else []
        if len(parts) >= 2:
            out.append(f"<p>{escape(match.group(1))}</p>")
            items.extend(part for part in parts if part)
            flush()
            continue
        out.append(f"<p>{escape(line)}</p>")
    flush()
    return "".join(out)


def retail_description(offer, lang_code: str) -> str:
    """Tiekėjo parduotuvės (nemus.lt) aprašymas tos pačios kalbos tekstui, jei yra."""
    sources = RETAIL_TEXT_SOURCES.get(getattr(offer.supplier, "code", ""), ())
    code = str(offer.external_id or "").strip().upper()
    if not sources or not code:
        return ""
    content = (
        ManufacturerContent.objects.filter(source__in=sources, language=lang_code, codes__contains=[code])
        .exclude(description="")
        .order_by("-updated_at")
        .first()
    )
    return retail_html(content.description) if content else ""


def product_retail_description(product_id: int, lang_code: str) -> str:
    """Bendras kelių variantų prekės tekstas: tik aprašymas, kurį turi bent 2 variantai (dažniausias).

    Visi skirtingi -> "" (aprašymai priklauso nuo varianto, lieka vertėjo bendras tekstas)."""
    offers = Offer.objects.filter(product_id=product_id, is_published=True).select_related("supplier").order_by("id")
    texts = [text for text in (retail_description(offer, lang_code) for offer in offers) if text]
    if not texts:
        return ""
    best, count = Counter(texts).most_common(1)[0]
    return best if count >= 2 or len(texts) == 1 else ""


_INTENSIFIER = re.compile(
    r"(?<!\bne\s)(?<!\bnėra\s)\b(?:itin|ypač|ypatingai)\s+(\w)", re.IGNORECASE
)


_LT_LETTERS = {
    "pl": re.compile(r"[ėįųūĖĮŲŪ]"),
    "lv": re.compile(r"[ąęėįųĄĘĖĮŲ]"),
    "et": re.compile(r"[ąčęėįųūĄČĘĖĮŲŪ]"),
}
_LT_WORDS = {
    "pl": re.compile(
        r"\b(?:ir|su|yra|iš)\b"
        r"|(?i:\b\w*[čšž]\w*(?:as|is|ys|us|ai|os|ių|ui|ės|ė|ą|o)\b)"
        r"|\b(?:[Mm]ešker|[Gg]uminuk|[Kk]abliuk|[Mm]asal[aoiu]|[Žž]vej|[Žž]ūkl|[Pp]avadėl|[Pp]lūd|[Bb]lizg|[Uu]žtikrin|[Aa]tsargin)\w*"
        r"|\b(?:[Rr]it(?:ė|ės|ei|ėms|ėmis)|[Vv]alas|[Pp]intas|[Ss]kirt(?:as|a|i|os))\b"
    ),
}


def wrong_language(content: dict, lang_code: str) -> bool:
    """Ne LT vertimas su lietuvišku lauku (lietuviškos raidės arba žodžiai, kurių tikslinėje kalboje nėra)."""
    letters = _LT_LETTERS.get(lang_code)
    if letters is None:
        return False
    words = _LT_WORDS.get(lang_code)
    return any(
        isinstance(value, str) and (letters.search(value) or (words and words.search(value)))
        for value in content.values()
    )


def _strip_intensifiers(text: str) -> str:
    """„itin tankiai“ -> „tankiai“; sakinio pradžioje didžioji raidė išlieka."""

    def repl(match):
        first = match.group(0)[0]
        return match.group(1).upper() if first.isupper() else match.group(1)

    return _INTENSIFIER.sub(repl, text or "")


def _config_key(prefix: str, lang_code: str) -> str:
    return f"{prefix}{lang_code}"


class Command(BaseCommand):
    help = (
        "Verčia offer'ių tekstus į tikslinę kalbą per OpenAI Batch API (lėtas, pigus).\n"
        "Eiga: --prepare (sugeneruoja JSONL) -> --submit (įkelia batch'ą) ->\n"
        "--status (patikrina) -> --apply (įrašo atgal į OfferText/ProductText).\n"
        "--language lt (default); ateityje lv/et/pl/de ir kt."
    )

    def add_arguments(self, parser):
        parser.add_argument("--language", default="lt", help="Tikslinė kalba (lt/lv/et/pl/de...)")
        parser.add_argument("--prepare", action="store_true", help="Sugeneruoti JSONL failą")
        parser.add_argument("--submit", action="store_true", help="Pateikti batch'ą OpenAI")
        parser.add_argument("--status", action="store_true", help="Patikrinti batch'o būseną")
        parser.add_argument("--apply", action="store_true", help="Įrašyti vertimus į DB")
        parser.add_argument("--batch-id", help="Ranka nurodytas batch_id")
        parser.add_argument("--model", default=None, help="OpenAI modelis (default iš config)")
        parser.add_argument("--limit", type=int, default=0, help="Riboti eilučių skaičių")
        parser.add_argument("--force", action="store_true", help="Versti viską iš naujo")
        parser.add_argument(
            "--products-only",
            action="store_true",
            help="Tik bendri kelių variantų prekių tekstai ('pt:'), be variantų OfferText",
        )
        parser.add_argument(
            "--seo-only",
            action="store_true",
            help="Generuoti tik seo_* laukus (name/description neperrašomi; EN rašoma į Product.seo_*)",
        )
        parser.add_argument("--out", default=None, help="Išvesties failas")
        parser.add_argument("--supplier", default=None, help="Versti tik šio tiekėjo offer'ius")

    def _language(self, code: str) -> Language:
        lang = Language.objects.filter(code=code, is_active=True).first()
        if not lang:
            raise CommandError(f"Language '{code}' nerastas arba neaktyvus (corecfg).")
        return lang

    def _system_prompt(self, lang: Language) -> str:
        if lang.code == "lt":
            return LT_SYSTEM_PROMPT
        lang_name = LANG_NAMES_EN.get(lang.code, lang.name or lang.code)
        return SYSTEM_PROMPT_TEMPLATE.format(lang=lang_name)

    def _seo_prompt(self, lang: Language) -> str:
        lang_name = LANG_NAMES.get(lang.code, lang.name or lang.code)
        return SEO_SYSTEM_PROMPT_TEMPLATE.format(lang=lang_name)

    def handle(self, *args, **options):
        lang = self._language(options["language"])
        options.setdefault("out", options["out"] or f"translation_{lang.code}_batch.jsonl")

        if options["seo_only"]:
            options["out"] = (
                options["out"]
                if options["out"] != f"translation_{lang.code}_batch.jsonl"
                else f"seo_{lang.code}_batch.jsonl"
            )

        if options["prepare"]:
            self._prepare(lang, options)
        elif options["submit"]:
            self._submit(lang, options)
        elif options["status"]:
            self._status(lang, options)
        elif options["apply"]:
            self._apply(lang, options)
        else:
            raise CommandError("Nurodyk veiksmą: --prepare/--submit/--status/--apply")

    # ---------- prepare ----------

    def _offers_to_translate(self, lang, force: bool, supplier=None):
        qs = Offer.objects.filter(is_published=True).select_related("product", "category")
        if supplier:
            qs = qs.filter(supplier__code=getattr(supplier, "code", supplier))
        if not force:
            qs = qs.exclude(
                id__in=OfferText.objects.filter(language=lang).values_list("offer_id", flat=True)
            )
        return qs

    @staticmethod
    def _product_targets(product_rows: dict, lang, force: bool = False) -> list:
        """'pt:<product_id>' – bendras kelių variantų prekės tekstas (ProductText)."""
        targets = []
        ids = [pid for pid in product_rows if pid]
        if not force:
            done = set(
                ProductText.objects.filter(
                    product_id__in=ids, language=lang, source_offer__isnull=True
                ).exclude(name="").values_list("product_id", flat=True)
            )
            ids = [pid for pid in ids if pid not in done]
        siblings: dict[int, list] = {}
        for sib in Offer.objects.filter(product_id__in=ids, is_published=True).order_by(
            "external_id"
        ):
            siblings.setdefault(sib.product_id, []).append(sib)
        for product_id in ids:
            offers = siblings.get(product_id) or []
            if len(offers) < 2:
                continue
            offer, offer_fields = product_rows[product_id]
            variants = []
            for sib in offers:
                attrs = _spec_attributes(sib.attributes, sib.name or "")
                entry = attrs or {"name": sib.name or ""}
                if entry not in variants:
                    variants.append(entry)
            fields = {
                key: value
                for key, value in offer_fields.items()
                if key not in ("name", "attributes", "technical_description")
            }
            fields["name"] = offer_fields.get("base_name") or offer.name or ""
            fields["variants"] = variants[:80]
            targets.append((f"pt:{product_id}", offer, fields))
        return targets

    def _seo_targets(self, lang, force: bool):
        """`custom_id` prefiksas nusako taikinį: 'ot:<id>' OfferText, 'p:<id>' Product.

        - bazinė kalba (en): SEO rašoma į Product.seo_* (nėra OfferText en)
        - kitos kalbos: į OfferText(target lang).seo_*, propaguojama į ProductText
        """
        targets: list[tuple[str, object, dict]] = []
        if lang.is_base:
            from apps.catalog.models import Product

            products = Product.objects.filter(
                is_active=True, offers__is_published=True
            ).distinct()
            if not force:
                products = products.filter(seo_title="")
            for product in products.iterator():
                context = {
                    "name": product.name or "",
                    "description": product.description or "",
                    "supplier_category": product.category_raw or "",
                    "supplier_subcategory": product.sub_category_raw or "",
                    "brand": product.brand.name if product.brand_id else "",
                }
                targets.append((f"p:{product.id}", product, context))
            return targets

        texts = OfferText.objects.filter(
            language=lang, offer__is_published=True
        ).select_related("offer", "offer__product")
        if not force:
            texts = texts.filter(seo_title="")
        for text in texts.iterator():
            offer = text.offer
            context = {
                "name": text.name or offer.name or "",
                "description": text.description or offer.description or "",
                "supplier_category": offer.category_raw or "",
                "supplier_subcategory": offer.sub_category_raw or "",
                "brand": offer.brand_name_raw or "",
            }
            targets.append((f"ot:{text.id}", text, context))
        return targets

    def _prepare(self, lang, options):
        seo_only = options["seo_only"]
        model = options["model"] or get_config("translation_model", DEFAULT_MODEL)

        if seo_only:
            targets = self._seo_targets(lang, options["force"])
        else:
            targets = []
            product_rows: dict = {}
            for offer in self._offers_to_translate(
                lang,
                options["force"] or options.get("products_only"),
                options.get("supplier"),
            ):
                fields = {
                    "name": offer.name or "",
                    "base_name": offer.base_name or "",
                    "description": offer.description or "",
                    "technical_description": offer.technical_description or "",
                    "supplier_category": offer.category_raw or "",
                    "supplier_subcategory": offer.sub_category_raw or "",
                    "brand": offer.brand_name_raw or "",
                }
                if (offer.extra or {}).get("is_accessory"):
                    fields["is_accessory"] = True
                if offer.category_id:
                    fields["shop_category"] = offer.category.name
                if wrong_language({"base_name": fields["base_name"]}, lang.code):
                    fields["base_name"] = ""
                if wrong_language({"shop_category": fields.get("shop_category")}, lang.code):
                    fields.pop("shop_category")
                attributes = _spec_attributes(offer.attributes, offer.name or "")
                manufacturer = None
                if not (offer.description or "").strip():
                    manufacturer = _manufacturer_source(offer)
                if manufacturer:
                    fields["description"], specs = manufacturer
                    fields["manufacturer_text"] = True
                    attributes = {**attributes, **specs}
                if attributes and (
                    manufacturer
                    or not ((offer.description or "").strip() or (offer.technical_description or "").strip())
                ):
                    fields["attributes"] = attributes
                if not options.get("products_only"):
                    targets.append((f"o:{offer.id}", offer, fields))
                product_rows.setdefault(offer.product_id, (offer, fields))
            if options.get("product_ids") is not None:
                only = set(options["product_ids"])
                product_rows = {pid: row for pid, row in product_rows.items() if pid in only}
            targets.extend(self._product_targets(product_rows, lang, options["force"]))

        if options["limit"]:
            targets = targets[: options["limit"]]
        if not targets:
            self.stdout.write(f"Nieko daryti '{lang.code}' – viskas jau užpildyta.")
            return

        total_tokens = 0
        system_prompt = self._seo_prompt(lang) if seo_only else self._system_prompt(lang)
        out_tokens = 300 if seo_only else 800
        written = 0
        with open(options["out"], "w", encoding="utf-8") as handle:
            for custom_id, _obj, fields in targets:
                if not any(fields.values()):
                    continue
                body = {
                    "model": model,
                    "temperature": 0.2,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": json.dumps(fields, ensure_ascii=False)},
                    ],
                }
                line = {
                    "custom_id": custom_id,
                    "method": "POST",
                    "url": "/v1/chat/completions",
                    "body": body,
                }
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")
                written += 1
                total_tokens += (
                    _estimate_tokens(system_prompt)
                    + _estimate_tokens(json.dumps(fields))
                    + out_tokens
                )

        self.stdout.write(self.style.SUCCESS(
            f"Paruošta {written} eilučių -> {options['out']}\n"
            f"Kalba: {lang.code} | Modelis: {model} | Režimas: {'seo-only' if seo_only else 'full'}\n"
            f"Apytikslis token'ų įvertis: ~{total_tokens:,}\n"
            f"(Batch API = 50% nuolaida)"
        ))

    # ---------- submit ----------

    def _submit(self, lang, options):
        file_path = options["out"]
        try:
            with open(file_path, "rb") as handle:
                upload = requests.post(
                    FILES_ENDPOINT,
                    headers={"Authorization": f"Bearer {settings.OPENAI_API_KEY}"},
                    files={"file": (file_path, handle, "application/jsonl")},
                    data={"purpose": "batch"},
                    timeout=300,
                )
        except FileNotFoundError as exc:
            raise CommandError(f"Failas {file_path} nerastas – paleisk --prepare pirmiausia.") from exc
        upload.raise_for_status()
        file_id = upload.json()["id"]
        self.stdout.write(f"Uploaded file: {file_id}")

        model = options["model"] or get_config("translation_model", DEFAULT_MODEL)
        batch = requests.post(
            BATCH_ENDPOINT,
            headers=_openai_headers(),
            json={
                "input_file_id": file_id,
                "endpoint": "/v1/chat/completions",
                "completion_window": "24h",
                "metadata": {"kind": f"translation_{lang.code}", "model": model},
            },
            timeout=60,
        )
        batch.raise_for_status()
        batch_id = batch.json()["id"]
        ConfigEntry.objects.update_or_create(
            key=_config_key(CONFIG_BATCH_PREFIX, lang.code), defaults={"value": batch_id}
        )
        ConfigEntry.objects.update_or_create(
            key=_config_key(CONFIG_LAST_RUN_PREFIX, lang.code),
            defaults={"value": timezone.now().isoformat()},
        )
        self.stdout.write(self.style.SUCCESS(f"Batch pateiktas: {batch_id}"))

    # ---------- status ----------

    def _status(self, lang, options):
        batch_id = options.get("batch_id") or get_config(_config_key(CONFIG_BATCH_PREFIX, lang.code), "")
        if not batch_id:
            raise CommandError("Batch ID nerastas (pateik --batch-id arba --submit).")
        response = requests.get(
            f"{BATCH_ENDPOINT}/{batch_id}", headers=_openai_headers(), timeout=30
        )
        response.raise_for_status()
        data = response.json()
        self.stdout.write(
            f"Batch {batch_id} ({lang.code}): status={data.get('status')} "
            f"completed={data.get('request_counts', {}).get('completed', 0)}/"
            f"{data.get('request_counts', {}).get('total', 0)} "
            f"failed={data.get('request_counts', {}).get('failed', 0)}"
        )
        if data.get("status") == "completed":
            self.stdout.write(
                f"Output file: {data.get('output_file_id')} (galima --apply)"
            )

    # ---------- apply ----------

    def _apply(self, lang, options):
        batch_id = options.get("batch_id") or get_config(_config_key(CONFIG_BATCH_PREFIX, lang.code), "")
        if not batch_id:
            raise CommandError("Batch ID nerastas.")
        response = requests.get(
            f"{BATCH_ENDPOINT}/{batch_id}", headers=_openai_headers(), timeout=30
        )
        response.raise_for_status()
        data = response.json()
        if data.get("status") != "completed":
            raise CommandError(f"Batch dar nesibaigęs: {data.get('status')}")
        output_file = data.get("output_file_id")
        if not output_file:
            raise CommandError("Batch neturi output_file_id.")

        out = requests.get(
            f"{FILES_ENDPOINT}/{output_file}/content",
            headers=_openai_headers(),
            timeout=300,
        )
        out.raise_for_status()

        rows = [json.loads(l) for l in out.text.splitlines() if l.strip()]
        offer_ids, text_ids, product_ids = [], [], []
        for row in rows:
            prefix, _, raw_id = str(row.get("custom_id", "")).partition(":")
            if not raw_id.isdigit():
                continue
            if prefix == "ot":
                text_ids.append(int(raw_id))
            elif prefix in ("p", "pt"):
                product_ids.append(int(raw_id))
            else:
                offer_ids.append(int(raw_id))

        from apps.catalog.models import Product

        offers = {
            o.id: o
            for o in Offer.objects.filter(id__in=offer_ids).select_related("product", "supplier")
        }
        texts = {
            t.id: t
            for t in OfferText.objects.filter(id__in=text_ids).select_related("offer", "offer__product")
        }
        products = {p.id: p for p in Product.objects.filter(id__in=product_ids)}

        ok = errors = 0
        for row in rows:
            prefix, _, raw_id = str(row.get("custom_id", "")).partition(":")
            content = self._row_content(row)
            if content is None or not raw_id.isdigit() or wrong_language(content, lang.code):
                errors += 1
                continue
            seo = self._seo_fields(content)

            if prefix == "p":
                product = products.get(int(raw_id))
                if not product:
                    errors += 1
                    continue
                for key, value in seo.items():
                    if value:
                        setattr(product, key, value)
                product.save(update_fields=list(seo.keys()) + ["updated_at"])
                ok += 1
                continue

            if prefix == "pt":
                if int(raw_id) not in products:
                    errors += 1
                    continue
                self._write_product_text(int(raw_id), lang, {
                    "name": (content.get("name") or "").strip(),
                    "base_name": (content.get("base_name") or "").strip(),
                    "description": product_retail_description(int(raw_id), lang.code)
                    or (content.get("description") or "").strip(),
                    **seo,
                })
                ok += 1
                continue

            if prefix == "ot":
                text = texts.get(int(raw_id))
                if not text:
                    errors += 1
                    continue
                for key, value in seo.items():
                    if value:
                        setattr(text, key, value)
                text.save(update_fields=list(seo.keys()) + ["updated_at"])
                offer = text.offer
                if offer and offer.product_id:
                    self._propagate_seo_to_product(offer, lang, seo)
                ok += 1
                continue

            offer = offers.get(int(raw_id))
            if not offer:
                errors += 1
                continue
            fields = {
                "name": (content.get("name") or "").strip(),
                "base_name": (content.get("base_name") or "").strip(),
                "description": retail_description(offer, lang.code)
                or (content.get("description") or "").strip(),
                "technical_description": (content.get("technical_description") or "").strip(),
                **seo,
            }
            OfferText.objects.update_or_create(offer=offer, language=lang, defaults=fields)
            if offer.product_id:
                self._propagate_to_product(offer, lang, fields)
            ok += 1

        self.stdout.write(self.style.SUCCESS(
            f"Įrašyta {ok} '{lang.code}' įrašų (klaidų: {errors})."
        ))

    @staticmethod
    def _row_content(row) -> dict | None:
        body = (row.get("response") or {}).get("body") or {}
        choices = body.get("choices") or []
        if not choices:
            return None
        try:
            content = json.loads(choices[0]["message"]["content"])
        except (json.JSONDecodeError, KeyError, IndexError):
            return None
        for key in ("description", "seo_description"):
            if isinstance(content.get(key), str):
                content[key] = _strip_intensifiers(content[key])
        return content

    @staticmethod
    def _seo_fields(content: dict) -> dict:
        return {
            "seo_title": (content.get("seo_title") or "").strip()[:255],
            "seo_description": (content.get("seo_description") or "").strip()[:320],
            "seo_keywords": (content.get("seo_keywords") or "").strip()[:255],
        }

    @staticmethod
    def _has_variants(product_id) -> bool:
        """Kelių variantų prekės tekstą rašo tik 'pt' eilutė (ne vienas variantas)."""
        return Offer.objects.filter(product_id=product_id, is_published=True).count() > 1

    @staticmethod
    def _write_product_text(product_id: int, lang, fields: dict) -> None:
        values = {k: v for k, v in fields.items() if v}
        if values.get("name"):
            values["slug"] = slugify(values["name"])[:220]
        ProductText.objects.update_or_create(
            product_id=product_id,
            language=lang,
            defaults={**values, "source_offer": None},
        )

    def _propagate_seo_to_product(self, offer, lang, seo):
        if self._has_variants(offer.product_id):
            return
        text = ProductText.objects.filter(
            product_id=offer.product_id, language=lang
        ).first()
        if text is None:
            ProductText.objects.create(
                product_id=offer.product_id,
                language=lang,
                source_offer=offer,
                **seo,
            )
            return
        if text.source_offer_id not in (None, offer.id):
            return
        changed = [k for k, v in seo.items() if v and getattr(text, k) != v]
        for key in changed:
            setattr(text, key, seo[key])
        if changed:
            text.source_offer = offer
            text.save(update_fields=[*changed, "source_offer", "updated_at"])

    def _propagate_to_product(self, offer, lang, fields):
        if self._has_variants(offer.product_id):
            return
        text = ProductText.objects.filter(
            product_id=offer.product_id, language=lang
        ).first()
        if text is None:
            ProductText.objects.create(
                product_id=offer.product_id,
                language=lang,
                source_offer=offer,
                slug=slugify(fields["name"])[:220] if fields.get("name") else "",
                **fields,
            )
            return
        if text.source_offer_id not in (None, offer.id):
            return
        changed = []
        for key, value in fields.items():
            if value and getattr(text, key) != value:
                setattr(text, key, value)
                changed.append(key)
        if not text.slug and fields.get("name"):
            text.slug = slugify(fields["name"])[:220]
            changed.append("slug")
        if changed:
            text.source_offer = offer
            text.save(update_fields=[*changed, "source_offer", "updated_at"])
