> [!IMPORTANT]
> **This Home Assistant integration is build with Claude.ai.**

# Extron DMP voor Home Assistant

Lees en bedien een **Extron DMP 64** (en DMP 64 Plus) vanuit Home Assistant via Telnet (Extron
SIS). Gains, mutes, mixpunten, groepen en presets, plus temperatuur en voedingsspanningen.
Wijzigingen via webinterface, frontpaneel of presets komen direct binnen als de DMP ze
doorstuurt (zie `push_messages_received` in de diagnosegegevens). De integratie kan
de configuratie van je DMP niet wijzigen: alleen uitlezen en bedienen is mogelijk.

## Ondersteunde apparaten

| Apparaat | Status |
|---|---|
| DMP 64, firmware 1.01 (60-1054-01) | afgestemd op diagnosegegevens van een echte unit |
| DMP 64 met nieuwere firmware | zou moeten werken; commando-indeling wordt automatisch herkend |
| DMP 64 Plus (C/V/AT) | virtuele returns worden herkend als de unit ze heeft |
| Andere Extron-apparaten | niet ondersteund; worden bij ontdekking overgeslagen |

Vereist Home Assistant **2026.11 of nieuwer**. Getest tegen 2026.11.3 en 2026.12.2.

## Installatie

**HACS:** voeg deze repository toe als *Custom repository* (type *Integration*), installeer
*Extron DMP* en herstart Home Assistant.

**Handmatig:** kopieer `custom_components/extron_dmp` naar `/config/custom_components/` en
herstart Home Assistant.

### Toevoegen

Staat je DMP op DHCP, dan meldt Home Assistant hem vanzelf onder *Ontdekt*. Anders:
*Instellingen → Apparaten & diensten → Integratie toevoegen → Extron DMP*.

| Veld | Uitleg |
|---|---|
| Host | IP-adres of hostnaam van de DMP |
| Poort | Telnetpoort, standaard 23 |
| Wachtwoord | administrator- of userwachtwoord; leeg als er geen is ingesteld |
| Gebruikte ingangen / uitgangen | kanalen met een eigen naam in de DMP zijn alvast aangevinkt |
| De DMP wordt soms uitgeschakeld | aanvinken als de DMP samen met je audio uitgaat (zie hieronder) |

Verandert het IP-adres van de DMP (DHCP), dan werkt de integratie het automatisch bij.

## Opties

*Instellingen → Apparaten & diensten → Extron DMP → Configureren*

| Optie | Standaard | Uitleg |
|---|---|---|
| Interval volledige verversing | 30 s | vangnet naast push; alleen ingeschakelde entiteiten |
| Aantal presets | 16 | aantal keuzes in de presetlijst; 0 verbergt hem |
| Gebruikte ingangen / uitgangen | met eigen naam | niet-gebruikte kanalen worden uitgeschakeld (niet verwijderd) |
| Weergave gainregelaars | schuif én dB-invoerveld | of alleen schuif, alleen invoerveld, automatisch |
| De DMP wordt soms uitgeschakeld | uit | stand-bymodus zonder foutmeldingen in het logboek |
| Stereoparen koppelen | aan | L/R-kanalen krijgen één gekoppelde gain en mute |
| Mediaspeler per uitgangszone | aan | volume en mute per paar of losse uitgang |
| Signaalmeters | uit | experimenteel; zie bekende beperkingen |
| Bediening toestaan | aan | uit = alleen uitlezen |

## Als de DMP uitgaat

Gaat je DMP samen met je audio uit, vink dan **De DMP wordt soms uitgeschakeld** aan (bij het
toevoegen of in de opties). Dan:

1. meldt de integratie het wegvallen één keer in het logboek (als info, niet als fout);
2. probeert hij vijf keer snel opnieuw (binnen ongeveer 2 minuten), stil;
3. gaat hij in **stand-by**: elke minuut een stille controle, zonder logmeldingen;
4. zodra de DMP aan gaat en een IP-adres vraagt (DHCP), wordt direct verbonden. Bij een vast
   IP-adres gebeurt dat bij de eerstvolgende controle (binnen een minuut).

Start Home Assistant terwijl de DMP uit staat, dan start de integratie gewoon met de bewaarde
gegevens: alle entiteiten zijn er (niet beschikbaar) en worden actief zodra de DMP aan gaat. Is
de DMP intussen vervangen of van firmware veranderd, dan verkent de integratie hem opnieuw.

De verbindingssensor (`binary_sensor.abeltjenl_verbinding`) heeft het attribuut `status`:
`online`, `reconnecting` of `standby`, handig voor automatiseringen en dashboards.

Zonder dit vinkje gaat de integratie ervan uit dat de DMP altijd aan staat: een onderbreking
wordt dan als waarschuwing gelogd en hij probeert opnieuw met oplopende tussenpozen (tot 60 s).

## Entiteiten

| Entiteit | Voorbeeld | Standaard |
|---|---|---|
| Gain (schuif) per ingang/uitgang | `number.abeltjenl_versterkerl_gain` | aan voor gebruikte kanalen |
| Gain (dB-invoer) | `number.abeltjenl_versterkerl_gain_db_invoer` | idem |
| Mute per ingang/uitgang | `switch.abeltjenl_versterkerl_mute` | idem |
| Gekoppelde stereo-gain, -invoer en -mute | `number.abeltjenl_versterker_gain` | aan |
| Mediaspeler per zone | `media_player.abeltjenl_versterker` | aan |
| Pre-mixer gain/mute, 24 mixpunten | `number.abeltjenl_mix_airport_l_versterkerl` | uit |
| Groepsmasters (alleen gedefinieerde groepen) | `number.abeltjenl_groep_2` | uit |
| Preset | `select.abeltjenl_preset` | uit (aanzetten in de entiteitenlijst) |
| Interne temperatuur, 5 voedingsspanningen | `sensor.abeltjenl_interne_temperatuur` | aan |
| Firmware, model, onderdeelnummer, verbinding | diagnose | aan |
| DMP opnieuw verkennen (knop) | `button.abeltjenl_dmp_opnieuw_verkennen` | aan |
| Signaalmeters | `sensor.abeltjenl_airport_l_meter` | alleen met optie |

Exacte entity_id's hangen af van de taal van je Home Assistant en de namen in je DMP.

**Stereoparen** worden herkend aan namen die alleen in L/R verschillen (`VersterkerL`/
`VersterkerR`, `AirPort-L`/`AirPort-R`, `Zaal links`/`Zaal rechts`). De gekoppelde gain toont
het gemiddelde en verschuift beide kanten samen, met behoud van de balans (attribuut
`balance`).

**Mediaspeler-volume:** 0–100% loopt lineair van −60 tot 0 dB; 0% is stil (−100 dB). Een stap
is 3 dB. Het attribuut `level_db` toont de echte waarde.

## Acties

### `extron_dmp.send_command`

Stuur een los SIS-commando en krijg het antwoord terug. Gebruik `{esc}` voor Escape en `{cr}`
voor carriage return. Alleen uitlees- en bedieningscommando's worden geaccepteerd.

```yaml
action: extron_dmp.send_command
data:
  command: "{esc}G60000AU{cr}"   # gain van uitgang 1 lezen (firmware 1.x: met {cr})
response_variable: dmp
```

## Toepassingen en voorbeelden

**Subwoofer 's avonds zachter:**

```yaml
automation:
  - alias: Subwoofer avondstand
    triggers:
      - trigger: time
        at: "22:00:00"
    actions:
      - action: number.set_value
        target:
          entity_id: number.abeltjenl_subwoofer_gain
        data:
          value: -12
```

**Alles dempen bij vertrek:**

```yaml
actions:
  - action: media_player.volume_mute
    target:
      entity_id:
        - media_player.abeltjenl_versterker
        - media_player.abeltjenl_subwoofer
    data:
      is_volume_muted: true
```

**Preset kiezen met een knop of scène:**

```yaml
actions:
  - action: select.select_option
    target:
      entity_id: select.abeltjenl_preset
    data:
      option: "Preset 2"
```

**Dashboard: schuif en dB-invoer naast elkaar:**

```yaml
type: entities
title: Versterker
entities:
  - entity: number.abeltjenl_versterker_gain
    name: Gain
  - entity: number.abeltjenl_versterker_gain_db_invoer
    name: Gain (dB)
  - entity: switch.abeltjenl_versterker_mute
    name: Mute
```

Met de mediaspelers werken ook spraakopdrachten zoals "zet de versterker zachter".

## Hoe de integratie met de DMP praat

- **Snel opstarten:** wat de DMP ondersteunt wordt één keer verkend en bewaard; volgende
  starts lezen alleen de waarden (~0,2 s). Een minuut na elke start wordt de DMP op de
  achtergrond opnieuw verkend; is er iets veranderd (bijv. een kanaalnaam), dan herlaadt de
  integratie zichzelf. Met de knop *DMP opnieuw verkennen* forceer je dat direct.
- **Push:** wijzigingen elders komen direct binnen (verbose mode 3, alleen voor de eigen
  sessie).
- **Verversen als vangnet:** elke 30 s alleen de ingeschakelde entiteiten; temperatuur en
  spanningen eens per 5 minuten.
- **Keepalive:** alleen als de verbinding 2 minuten stil is geweest.
- **Herverbinden:** automatisch met oplopende wachttijd (5 s tot 60 s). Een gewijzigd
  wachtwoord start de herauthenticatie.

## Veiligheid: je DMP-configuratie blijft ongemoeid

- **Vaste lijst van toegestane commando's** in `client.py`: alleen uitlezen en bediening
  (gain, mute, groepsniveau, preset *oproepen*). Presets opslaan of hernoemen, namen,
  netwerk, DSP-blokken, resetten of bestanden schrijven worden geweigerd voordat ze de DMP
  bereiken, ook via `send_command`.
- **Toevoegen, opstarten, verkennen en verversen lezen alleen.** Er worden nooit waarden
  teruggezet.
- **Ontdekking** leest alleen de welkomsttekst; er wordt niets verstuurd.

Gain- en mutewijzigingen zijn live-instellingen die de DMP zelf onthoudt, net als bediening via
de webinterface.

## Bekende beperkingen

- **Signaalmeters:** een DMP 64 met firmware 1.x beantwoordt meterverzoeken met `0*0000` en
  geeft geen niveaus door. Blijven ze 10 minuten gelijk, dan verschijnt onder *Reparaties* een
  melding met een knop om ze uit te zetten.
- **Presetnamen** worden door firmware 1.x niet doorgegeven; de lijst toont "Preset 1" enz.
  Welke preset actief is, is pas bekend na een oproep (via Home Assistant of elders).
- **Gainbereiken** zijn per categorie vastgelegd (`const.py`); de DMP weigert waarden buiten zijn
  echte bereik met foutcode E13.
- Eén DMP per integratie-item; meerdere DMP's kun je elk apart toevoegen.

## Problemen oplossen

1. **Diagnosegegevens:** apparaatpagina → ⋮ → *Diagnostische gegevens downloaden*. Bevat elk
   commando en antwoord van het opstarten (`setup_traffic`), het aantal ontvangen push-meldingen
   en of de start uit de cache kwam. Het wachtwoord staat er nooit in.
2. **Debuglogging:**

   ```yaml
   logger:
     logs:
       custom_components.extron_dmp: debug
   ```

3. **Probe-script** (op een computer in hetzelfde netwerk, alleen leescommando's):
   `python3 tools/dmp_probe.py 192.168.1.50`
4. **Entiteiten ontbreken na een wijziging in de DMP:** druk op *DMP opnieuw verkennen*.

## Verwijderen

1. *Instellingen → Apparaten & diensten → Extron DMP → ⋮ → Verwijderen*. De bewaarde verkenning
   wordt daarbij ook verwijderd; op de DMP zelf verandert niets.
2. Optioneel: verwijder de integratie in HACS, of de map `custom_components/extron_dmp`, en
   herstart Home Assistant.

## Ontwikkelen en testen

Quality Scale: **Gold** (zie `quality_scale.yaml`). 88 tests tegen een nagebootste DMP 64 (incl. het gedrag van firmware 1.01 en storingen),
testdekking 100% (regels én vertakkingen, zonder uitzonderingen):

```bash
uv pip install "pytest-homeassistant==2026.12.2" pytest-cov
pytest --cov=custom_components.extron_dmp --cov-branch
mypy   # strict, ingesteld in pyproject.toml
```
