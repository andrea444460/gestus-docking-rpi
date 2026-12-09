# Estrazione registrazioni GNSS/IMU

Script Python 3.9+ (solo libreria standard) per Raspberry Pi OS. Trova le chiavette USB dei sensori, copia i file di registrazione `.dat` e li organizza per sessione e per sensore. Sulle chiavette lo script **legge soltanto**: non cancella e non modifica nulla.

Un file valido ha questo nome:

```text
<DEVICE_ID>_REC_<YYYYMMDDHHmmss><mmm>.dat
```

Esempio: `SGS1A26110001_REC_20261125165856873.dat` (25 novembre 2026, 16:58:56.873). I file che non rispettano il pattern (`im19_config.dat`, `um980_config.dat`, `lg290p_config.dat`, log, file di sistema) vengono ignorati.

Due sensori fanno parte della stessa registrazione se l'avvio del file cade entro `--window-seconds` (default 90) **dall'inizio della sessione**, cioè dal file più vecchio del gruppo. Non si tronca il timestamp al minuto: `16:58:56` e `16:59:05` finiscono nella stessa cartella. Se lo stesso `DEVICE_ID` compare due volte nella finestra, lo script avvisa e copia entrambi i file senza sovrascrivere. Un anno precedente al 2020 (tipicamente `1970`, RTC non ancora allineato) va in `_UNSYNCED_TIME/<DEVICE_ID>/`.

Dopo la copia lo script fa tre passate, sempre fuori dalla chiavetta:

1. Split con `gestus_split.py` (solo file il cui header è `GESTUS DATA FILE`), in un'area di lavoro.
2. Copia di `_header.txt`, `_gnss.bin` e `_imu.bin` nella cartella della sessione. Il `.dat` grosso viene cancellato da lì appena header e IMU ci sono.
3. Conversione di `_gnss.bin` in RINEX 3.04 con `convbin` (`-os -od`). SGS1 è Unicore (`-r unicore`), SGS2 è RTCM3 (`-r rtcm3`). A conversione riuscita il `_gnss.bin` viene cancellato.

`convbin` è cercato nel `PATH` e poi in `~/.local/bin/convbin`.

```text
<output_dir>/
├── REC_20261125_165856/
│   ├── session_manifest.json
│   ├── SGS1A26110001/
│   │   ├── SGS1A26110001_REC_20261125165856873_header.txt
│   │   ├── SGS1A26110001_REC_20261125165856873_imu.bin
│   │   ├── SGS1A26110001_REC_20261125165856873_gnss.obs
│   │   └── SGS1A26110001_REC_20261125165856873_gnss.nav
│   └── SGS1A26110002/
│       └── SGS1A26110002_REC_20261125165905114.dat
└── _UNSYNCED_TIME/
    └── SGS1A26110005/
        └── SGS1A26110005_REC_19700101000012000.dat
```

`session_manifest.json` riporta l'id sessione, il timestamp di inizio, la finestra e, per ogni sensore, nome file, dimensione, SHA-256, timestamp estratto dal nome e ora della copia.

La copia passa da un file `.tmp` nella cartella di destinazione (`shutil.copy2`), controlla la dimensione e, con `--verify-hash`, lo SHA-256, poi rinomina. Se si rilancia lo script con le stesse chiavette, i file già presenti (stesso nome e stessa dimensione, e stesso hash se `--verify-hash`) vengono saltati e non si crea una seconda sessione. Se una chiavetta si stacca durante la lettura, l'errore viene loggato, il `.tmp` parziale rimosso e si prosegue con gli altri sensori.

## Comandi

Rilevamento automatico delle USB montate (`lsblk`, memorie con `TRAN=usb` o rimovibili; `/`, `/boot` e `/boot/firmware` sono esclusi). Le USB collegate ma non montate producono un warning con il nome `/dev/sdX`.

```bash
python3 extract_sensors.py --output-dir "$HOME/gnss-sessions" --verify-hash
```

Anteprima, senza scrivere nulla:

```bash
python3 extract_sensors.py --output-dir "$HOME/gnss-sessions" --dry-run -v
```

Sorgenti indicate a mano (prove al banco, o mount fatti per porta USB):

```bash
python3 extract_sensors.py \
  --output-dir "$HOME/gnss-sessions" \
  --usb-roots /media/admin/0073-6000 /media/admin/0073-60001 \
  --window-seconds 90 \
  --log-file "$HOME/gnss-sessions/extract.log"
```

| Argomento | Ruolo |
| --- | --- |
| `--output-dir` | Cartella di destinazione (obbligatorio) |
| `--usb-roots` | Una o più cartelle al posto del rilevamento automatico |
| `--date` | Solo le registrazioni di quel giorno, `YYYY-MM-DD` |
| `--window-seconds` | Finestra di raggruppamento, default 90 |
| `--verify-hash` | Controllo SHA-256 dopo la copia |
| `--dry-run` | Solo analisi e stampa della struttura |
| `--log-file` | Copia del log su file |
| `--brief` | In console solo il riepilogo corto, per il launcher |
| `-v` / `--verbose` | Log DEBUG, compresi i file ignorati |

Codice di uscita `0` se non ci sono errori di lettura o copia, `1` altrimenti. I warning (USB non montata, stesso sensore due volte nella finestra, orario 1970) non da soli fanno fallire il comando.

Con la finestra di default, due registrazioni distinte partite a meno di 90 secondi l'una dall'altra finiscono nella stessa sessione. Se sul campo le sessioni sono più ravvicinate, abbassare la finestra, per esempio `--window-seconds 30`.

## Automount su Raspberry Pi

`udisks2` (attivo di serie su Raspberry Pi OS desktop) monta le chiavette in `/media/<utente>/<UUID>`. Lo script può girare a mano, da cron o da un timer systemd **dopo** il mount: è idempotente, quindi rilanciarlo non duplica i file.

Esempio cron, ogni minuto, log in append:

```cron
* * * * * /usr/bin/python3 /home/admin/Desktop/ScriptEstrazioneFile/extract_sensors.py --output-dir /home/admin/gnss-sessions --verify-hash >> /home/admin/gnss-sessions/cron.log 2>&1
```

Esempio di servizio oneshot, da abbinare a un timer o da lanciare quando le chiavette risultano montate:

```ini
[Service]
Type=oneshot
User=admin
ExecStart=/usr/bin/python3 /home/admin/Desktop/ScriptEstrazioneFile/extract_sensors.py --output-dir /home/admin/gnss-sessions --verify-hash
```

In alternativa a `udisks2` si può usare `usbmount`, che monta sotto `/media/usb0`, `/media/usb1`, … Lo script vede quei mount tramite `lsblk`.

### Chiavette con lo stesso UUID

Queste memorie escono con lo stesso seriale di volume FAT (`0073-6000`) e lo stesso seriale USB. `udisks2` allora ne monta solo una parte e le altre restano visibili in `lsblk` ma senza mountpoint: lo script emette un warning (`/dev/sdb1`, `/dev/sdc1`, …) e non le legge.

Per montarle tutte, usare il percorso fisico della porta (`/dev/disk/by-path/…-part1`), che è distinto anche quando UUID e seriale coincidono. Mount in sola lettura:

```bash
sudo mkdir -p /mnt/sensors
for link in /dev/disk/by-path/*-usb-*-part1; do
  dev=$(readlink -f "$link")
  name=$(basename "$dev")
  sudo mkdir -p "/mnt/sensors/$name"
  mountpoint -q "/mnt/sensors/$name" || sudo mount -o ro "$dev" "/mnt/sensors/$name"
done
python3 extract_sensors.py --output-dir "$HOME/gnss-sessions" --usb-roots /mnt/sensors/*
```

Il mount in sola lettura è una cautela in più: lo script comunque non scrive sulle sorgenti.

## Piattaforma / MinIO (pp_sw)

Dopo l'estrazione:

1. `create_platform_session.py --session-dir ~/gnss-sessions/REC_…` crea subject/device/recording e `.platform_session.json`.
2. `upload_platform_session.py --session-dir …` prepara `upload_staging/` (segmenti OpenSim da `device position` nell'header) e carica su MinIO.

`prepare` accetta già i value OpenSim (`pelvis`, `femur_l`, `calcn_r`, …) e mappa anche le label UI (`left-foot`→`calcn_l`, `right-thigh`→`femur_r`, …). Layout ammessi: 3 (`torso`,`calcn_l`,`calcn_r`) o 7 lower-body. Extract mette i file in `<sessione>/<posizione>/`; `prepare` ricava il `DEVICE_ID` dal nome file (`SGS1…` / `SGS2…`). SGS2 resta `has_gnss: false` (niente RTK), ma se c’è `*_gnss.obs` viene messo in staging per lo shift tempo IMU←RINEX su pp_sw.

`base.obs` / `base.nav`: non ancora gestiti in docking (TODO).

Credenziali: `~/.config/gestus/platform.env` (`PLATFORM_*`, `MINIO_*`).

## Test

```bash
python3 -m unittest tests.test_extract_sensors
python3 tests/test_create_platform_session.py
python3 tests/test_prepare_platform_session.py
```

I test usano cartelle temporanee, non le chiavette. Coprono il cambio minuto nella stessa sessione, due registrazioni nello stesso giorno, i file con anno 1970, il secondo lancio senza duplicati, i nomi non conformi, lo stesso sensore due volte nella finestra e un errore di lettura che non blocca gli altri file.
