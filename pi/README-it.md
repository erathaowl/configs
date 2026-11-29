# Pi Sandbox

Due modalità per eseguire `pi-coding-agent` in sandbox: una sandbox Docker con persistenza rolling tramite `docker commit` e una sandbox Incus persistente. Entrambe le baseline includono Ruff.

## Parte I — Sandbox Docker con persistenza rolling

Questo approccio mantiene la semplicità e l'isolamento filesystem della sandbox Docker usa-e-getta, conservando però tra le esecuzioni i tool installati dentro il container.

Ogni sessione crea un nuovo container a partire da un'immagine rolling. Quando Pi termina, il container fermo viene salvato nuovamente nella stessa immagine tramite `docker commit` e poi eliminato.

```text
pi-agent:rolling
      |
      | docker run
      v
container temporaneo
      |
      | Pi installa tool / modifica il rootfs
      v
docker commit
      |
      v
pi-agent:rolling aggiornata
```

Il progetto corrente continua a essere montato dall'host in `/workspace`, mentre lo stato di Pi è conservato separatamente nel named volume `pi-home`, montato in `/root/.pi`.

### Dockerfile

```dockerfile
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

# Install base tools
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        git \
        ripgrep \
        curl \
        nano \
        python3 \
        python3-pip \
        python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js 24 and update npm
RUN curl -fsSL https://deb.nodesource.com/setup_24.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install --global npm@latest \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Install Astral uv
RUN curl -LsSf https://astral.sh/uv/install.sh \
    | env UV_INSTALL_DIR="/usr/local/bin" UV_NO_MODIFY_PATH=1 sh

# Install Ruff globally through uv
RUN UV_TOOL_DIR=/opt/uv-tools \
    UV_TOOL_BIN_DIR=/usr/local/bin \
    uv tool install ruff@latest

# Install Pi coding agent
RUN npm install \
    --global \
    --ignore-scripts \
    @earendil-works/pi-coding-agent

WORKDIR /workspace
CMD ["pi"]
```

La baseline Docker replica ora lo stack software Incus: Ubuntu 24.04, Node.js 24, npm aggiornato, Astral `uv`, Ruff, Python, Git, ripgrep e Pi coding agent. Ruff viene installato globalmente tramite `uv tool install ruff@latest`.

### Build iniziale dell'immagine

Costruire l'immagine rolling iniziale dal Dockerfile:

```powershell
docker build -t pi-agent:rolling .
```

Serve per il setup iniziale o quando si vuole ricreare intenzionalmente la baseline dal Dockerfile.

### Modello di persistenza

I tre tipi di stato vengono gestiti separatamente:

```text
Directory corrente host -> /workspace   bind mount
Stato di Pi             -> /root/.pi    named volume: pi-home
Filesystem container    -> commit       image: pi-agent:rolling
```

I file sotto `/workspace` restano sull'host. Configurazione e altro stato di Pi sotto `/root/.pi` rimangono nel named volume. I tool installati nel resto del filesystem del container, per esempio tramite `apt`, `npm -g`, `pip` o comandi analoghi, vengono acquisiti da `docker commit` e saranno disponibili nella sessione successiva.

Docker non include nel `docker commit` il contenuto dei bind mount e dei volume, comportamento voluto in questa configurazione.

### Funzione da aggiungere a `profile.ps1`

```powershell
function pi-sandbox {
    $name = "pi-sandbox-$PID"

    if ($args.Count -gt 0 -and $args[0] -eq "shell") {
        docker run --name $name -it --mount "type=bind,source=$($PWD.Path),target=/workspace" --mount "type=volume,source=pi-home,target=/root/.pi" -w /workspace pi-agent:rolling bash
    }
    else {
        docker run --name $name -it --mount "type=bind,source=$($PWD.Path),target=/workspace" --mount "type=volume,source=pi-home,target=/root/.pi" -w /workspace pi-agent:rolling pi @args
    }

    docker commit $name pi-agent:rolling | Out-Null
    docker rm $name | Out-Null
}
```

Ricaricare il profilo:

```powershell
. $PROFILE
```

Poi eseguire Pi da qualsiasi progetto:

```powershell
cd C:\path\to\project
pi-sandbox
```

Gli argomenti vengono inoltrati direttamente a Pi:

```powershell
pi-sandbox --help
```

Per aprire una shell Bash interattiva al posto di Pi:

```powershell
pi-sandbox shell
```

Il `docker run -it` rimane in foreground fino all'uscita da Pi. La funzione esegue quindi il commit del filesystem del container in `pi-agent:rolling` ed elimina il container fermo. L'esecuzione successiva parte dall'immagine aggiornata e monta la nuova directory corrente in `/workspace`.

Un eventuale container rimasto dopo un'interruzione della shell può essere individuato con:

```powershell
docker ps -a --filter "name=pi-sandbox-"
```

---

## Parte II — Sandbox Incus persistente

Questa configurazione usa un container Incus persistente e unprivileged per un solo utente host. Pi gira come root al suo interno, mappato su quell'utente sull'host. Ogni sessione monta il progetto corrente in `/ws/<nome>-<hash>`. Configurazione, estensioni, skill, cache e strumenti installati persistono tra le esecuzioni. Progetti diversi possono restare aperti contemporaneamente nella stessa istanza.

> Lo YAML seguente è configurato per ARM64 (`aarch64`). Su host `x86_64`, usare `architecture: x86_64` e `http://archive.ubuntu.com/ubuntu` come `source.url`.

### 1. Prerequisiti

```bash
sudo apt update
sudo apt install -y incus debootstrap snapd zsh python3 util-linux
sudo snap install distrobuilder --classic
```

Per usare Incus senza `sudo`:

```bash
sudo adduser "$USER" incus-admin
```

`incus-admin` concede pieno controllo sul daemon Incus. Uscire e rientrare
nella sessione utente perché diventi un gruppo supplementare del normale
login. Configurare la mappa con il proprio gruppo primario abituale: una
shell temporanea `newgrp incus-admin` cambia `id -g` e assocerebbe il container
al gruppo primario errato. `flock`, fornito da `util-linux`, coordina le
operazioni concorrenti del launcher e dello script di configurazione.

### 2. `pi-sandbox.yaml`

```yaml
image:
  name: pi-sandbox
  distribution: ubuntu
  release: noble
  description: Pi coding agent sandbox
  architecture: aarch64

source:
  downloader: debootstrap
  url: http://ports.ubuntu.com/ubuntu-ports
  components:
    - main
    - universe

packages:
  manager: apt
  update: true
  cleanup: true

  sets:
    - packages:
        - bash
        - ca-certificates
        - git
        - ripgrep
        - curl
        - nano
        - python3
        - python3-pip
        - python3-venv
        - systemd-resolved
      action: install
      flags:
        - --no-install-recommends

files:
  - path: /etc/systemd/network/10-eth0.network
    generator: dump
    content: |-
      [Match]
      Name=eth0

      [Network]
      DHCP=ipv4
      IPv6AcceptRA=no

actions:
  - trigger: post-packages
    action: |-
      #!/bin/bash
      set -euxo pipefail

      # Configure networking
      systemctl enable systemd-networkd
      systemctl enable systemd-resolved

      rm -f /etc/resolv.conf
      ln -sf ../run/systemd/resolve/stub-resolv.conf /etc/resolv.conf

      # Install Node.js 24 and npm
      curl -fsSL https://deb.nodesource.com/setup_24.x | bash -
      apt-get install -y --no-install-recommends nodejs

      # Update npm
      npm install --global npm@latest

      # Install Astral uv
      curl -LsSf https://astral.sh/uv/install.sh \
        | env UV_INSTALL_DIR="/usr/local/bin" UV_NO_MODIFY_PATH=1 sh

      # Install Ruff globally through uv
      UV_TOOL_DIR=/opt/uv-tools \
      UV_TOOL_BIN_DIR=/usr/local/bin \
        uv tool install ruff@latest

      # Install Pi coding agent
      npm install \
        --global \
        --ignore-scripts \
        @earendil-works/pi-coding-agent

      mkdir -p /workspace

      apt-get clean
      rm -rf /var/lib/apt/lists/*

mappings:
  architecture_map: debian
```

### 3. Build idempotente

Salvare come `build.sh`:

```bash
#!/usr/bin/env bash
set -euo pipefail

IMAGE_ALIAS="pi-sandbox"

incus image alias delete "local:$IMAGE_ALIAS" 2>/dev/null || true

sudo distrobuilder build-incus \
    --type=unified \
    --import-into-incus="$IMAGE_ALIAS" \
    pi-sandbox.yaml
```

Poi:

```bash
chmod +x build.sh
./build.sh
```

### 4. Storage

```bash
incus storage show local:pi-storage >/dev/null 2>&1 || \
    incus storage create local:pi-storage dir
```

### 5. Rete privata NAT

```bash
incus network show local:pi-sandbox-net >/dev/null 2>&1 || \
    incus network create local:pi-sandbox-net \
        ipv4.address=10.240.0.1/24 \
        ipv4.nat=true \
        ipv6.address=none
```

### 6. UFW

Se UFW è attivo:

```bash
sudo ufw allow in on pi-sandbox-net to any port 67 proto udp
sudo ufw allow in on pi-sandbox-net to any port 53
sudo ufw route allow in on pi-sandbox-net from 10.240.0.0/24
```

Le tre regole consentono rispettivamente DHCP, DNS e traffico inoltrato/NAT verso Internet.

### 7. Istanza persistente

Creare l'istanza ferma, usando il daemon Incus locale:

```bash
incus info local:pi-sandbox >/dev/null 2>&1 || \
    incus init local:pi-sandbox local:pi-sandbox \
        --storage pi-storage \
        --network pi-sandbox-net
```

Per un'istanza esistente seguire la [migrazione](#migrazione-di-unistanza-esistente)
prima di modificarne la configurazione. La mappatura UID/GID appartiene
all'istanza: richiede uno stop/start, mentre l'immagine e la sua architettura
rimangono valide.

### 8. File host

Creare `/etc/pi`, quindi collocarvi credenziali, prompt e impostazioni esistenti
prima di impostare i permessi. Conservare le credenziali funzionanti.

```bash
sudo install -d -m 700 /etc/pi
sudo chown root:root /etc/pi/auth.json /etc/pi/APPEND_SYSTEM.md /etc/pi/settings.json
sudo chmod 600 /etc/pi/auth.json /etc/pi/APPEND_SYSTEM.md /etc/pi/settings.json
```

### 9. Mount di credenziali e configurazione

Per una nuova istanza ferma, aggiungere questi device. Un'istanza esistente può
conservarli insieme ai contenuti attuali.

```bash
incus config device add local:pi-sandbox pi-auth disk \
    source=/etc/pi/auth.json \
    path=/root/.pi/agent/auth.json \
    shift=true

incus config device add local:pi-sandbox pi-append-system-prompt disk \
    source=/etc/pi/APPEND_SYSTEM.md \
    path=/root/.pi/agent/APPEND_SYSTEM.md \
    shift=true

incus config device add local:pi-sandbox pi-settings.json disk \
    source=/etc/pi/settings.json \
    path=/root/.pi/agent/settings.json \
    shift=true
```

Questi device mantengono `shift=true`: i file posseduti da root sull'host vengono
presentati come file di root anche nel container. Pi continua a leggere e
aggiornare il proprio stato sotto `/root/.pi/agent`.

Per i progetti il launcher aggiunge invece un disco temporaneo
`piw-<nome>-<hash>` con `shift=false`, montato in `/ws/<nome>-<hash>`.
`/workspace` rimane una directory interna al container usata da `pi list`; il
launcher gestisce tutti i bind mount dei progetti.

### 10. Configurazione dell'utente host

Dalla radice del repository, eseguire lo script con l'utente ordinario che
utilizzerà Pi:

```bash
bash pi/configure-incus-user.sh
```

Lo script opera su `local:pi-sandbox`, richiede un'istanza ferma e unprivileged e
rifiuta device `piw-*` residui o il vecchio device `workspace`. Rifiuta inoltre
l'esecuzione come root o tramite `sudo`, e mappature personalizzate incompatibili.

Configura l'UID `0` del container sull'UID restituito da `id -u` sull'host e il GID
`0` sul valore restituito da `id -g`. UID e GID vengono trattati separatamente.
Lo script di setup verifica la configurazione dell'istanza. Prima di montare un
progetto, il launcher controlla la mappa attiva leggendo `/proc/self/uid_map` e
`/proc/self/gid_map` nel container. La mappatura resta fissa durante le sessioni e
associata a un solo utente host. Una modifica dell'UID o del GID primario
host richiede una riconfigurazione deliberata a istanza ferma. Script e
launcher condividono un lock in
`${XDG_RUNTIME_DIR:-$HOME/.cache}/pi-incus/instance.lock`; il launcher lo
rilascia mentre Pi lavora, consentendo sessioni parallele su progetti diversi.

Quando l'host usa `/etc/subuid` e `/etc/subgid`, l'account root deve poter mappare
questi identificativi. Se manca un'allocazione, lo script stampa il comando esatto
`sudo usermod --add-subuids ... root` o `--add-subgids ... root` e termina.
Verificare ed eseguire i comandi indicati, quindi rilanciare lo script, conservando
gli intervalli già presenti. Una configurazione host incompleta richiede una
correzione preliminare. Lo script lascia i file host all'amministratore.

Prima della prima modifica alla mappa, lo script salva la configurazione
istanza in
`${XDG_STATE_HOME:-$HOME/.local/state}/pi-incus/<timestamp>.<random>/pi-sandbox.yaml`,
con permessi privati, e stampa il percorso. Ripeterlo con la stessa mappa è
innocuo. Il backup della configurazione comprende solo i metadati dell'istanza;
il filesystem e i file montati dall'host richiedono copie separate.

### 11. Installazione del launcher Zsh

Il launcher di riferimento è [bash/modules/pi.sh](../bash/modules/pi.sh).
L'helper Incus richiede Zsh. Eliminare dai file di avvio della shell la vecchia
funzione Bash `pi-sandbox` riportata nelle versioni precedenti di questa guida.

Dalla radice del repository installare il modulo della stessa versione dello
script di configurazione:

```bash
mkdir -p "$HOME/.config/aliases.d"
install -m 644 bash/modules/pi.sh "$HOME/.config/aliases.d/pi.sh"
```

In Zsh, caricarlo nella sessione corrente:

```zsh
source "$HOME/.config/aliases.d/pi.sh"
```

Il core degli alias del repository carica automaticamente questo modulo; vedere
la [guida della configurazione shell](../bash/readme.md). Quando la versione
corrispondente sarà su `main`, anche `aliases-install pi` potrà installarla o
aggiornarla. Caricare il modulo aggiornato in tutti i terminali Zsh aperti oppure
aprire terminali nuovi prima di usare Pi.

### 12. Utilizzo e progetti paralleli

```zsh
cd ~/projects/example
pi
pi --help
pi shell
pi shell -lc 'pwd'
pi list
```

Pi e `pi shell` continuano a girare come root nel container unprivileged.
Restano disponibili `apt`, i tool npm globali, la home di root e le estensioni
persistenti. I file creati come root nei bind mount dei progetti appartengono
all'utente host mappato. Le modifiche sullo stesso inode preservano il
proprietario; i file sostitutivi ricevono quello del processo che li crea.
Le directory con bit setgid possono determinare il gruppo dei nuovi file.
Questa configurazione mappa solo il tuo UID e GID primario; l'accesso tramite
altri gruppi host o ACL può richiedere una mappatura aggiuntiva da valutare.

Progetti diversi possono restare aperti in due terminali contemporaneamente.
Le sessioni usano la stessa mappa e condividono strumenti, credenziali e progetti
montati. Il launcher usa una subshell Zsh con trap e descrittori del lock privati.
Il cleanup su `EXIT` rimuove il proprio workspace e arresta l'istanza dopo la
rimozione dell'ultimo; anche i gestori dei segnali terminano passando da quel
cleanup. La proprietà dei file rimane intatta, senza `chown` ricorsivi. Un errore
di Pi o della shell conserva il proprio codice di uscita; se il comando riesce
e il cleanup fallisce, il launcher restituisce un errore.

Un progetto già montato viene rifiutato. Dopo aver verificato che un mount residuo
sia privo di una sessione attiva, rimuoverlo con:

```zsh
pi force-remove example-a1b2c
```

Usare l'ID mostrato dal launcher, senza il prefisso `piw-`. La rimozione forzata
scollega il workspace e lascia invariata la proprietà dei file. Gli eventuali
file con proprietari indesiderati lasciati dalle vecchie sessioni richiedono una
correzione manuale mirata; verificare le proprietà miste prima di modifiche
ricorsive.

### Migrazione di un'istanza esistente

Terminare tutte le sessioni Pi e `pi shell`, quindi esaminare istanza e device:

```bash
incus info local:pi-sandbox
incus config show local:pi-sandbox --expanded
```

Rimuovere i device confermati orfani con
`incus config device remove local:pi-sandbox piw-<project-id>`.
Se l'istanza è ancora in esecuzione, arrestarla e mantenerla ferma durante la
configurazione:

```bash
incus stop local:pi-sandbox
```

Saltare lo stop se l'istanza è già ferma. Prima di installare il nuovo launcher,
salvare configurazione, launcher attuale e stato esterno:

```bash
migration_backup="$HOME/pi-incus-backup-$(date +%Y%m%d-%H%M%S)"
install -d -m 700 "$migration_backup"
incus config show local:pi-sandbox > "$migration_backup/pi-sandbox.yaml"
cp -pL "$HOME/.config/aliases.d/pi.sh" "$migration_backup/pi.sh"
sudo tar -C /etc -cpf "$migration_backup/etc-pi.tar" pi
sudo chmod 600 "$migration_backup/etc-pi.tar"
incus snapshot create local:pi-sandbox before-host-user-mapping
printf 'Migration backup: %s\n' "$migration_backup"
```

Se il vecchio launcher era installato altrove, salvare quel file. Lo snapshot
conserva il filesystem dell'istanza, inclusi i tool sotto `/root` e `/usr/local`.
I workspace host e `/etc/pi` restano esterni: l'archivio sopra copre `/etc/pi`.
Mantenere i normali backup dei progetti. Con il driver storage `dir`, lo snapshot
può richiedere una copia completa dei dati dell'istanza.

Un'installazione precedente può conservare il device permanente `workspace`
montato in `/workspace`. Verificarne sorgente e destinazione nella configurazione
espansa. Se corrisponde al vecchio bind mount del progetto o di `/tmp` descritto
in questa guida, rimuoverlo:

```bash
incus config device remove local:pi-sandbox workspace
```

Se il device è ereditato da un profilo, verificare quali istanze usano il profilo
prima di modificarlo; lo script rifiuta anche questo caso. Conservare i device
`pi-auth`, `pi-append-system-prompt` e `pi-settings.json` con `shift=true`.

Eseguire `bash pi/configure-incus-user.sh` dalla radice del repository, risolvere
eventuali problemi di allocazione host segnalati, quindi installare e caricare il
modulo Zsh corrispondente come mostrato sopra. Il successivo avvio usa la nuova
mappatura, preservando home di root e strumenti installati.

### Verifica della proprietà durante la sessione

Usare una directory host temporanea. Nel primo terminale Zsh:

```zsh
test_dir="$(mktemp -d "$HOME/pi-ownership-test.XXXXXX")"
printf 'Host test directory: %s\n' "$test_dir"
cd "$test_dir"
pi shell
```

Nella shell del container:

```bash
id
printf 'first\n' > owner-check.txt
printf 'second\n' >> owner-check.txt
stat -c '%u:%g %n' owner-check.txt
```

Lasciare aperta la shell. In un secondo terminale host sostituire il percorso con
quello stampato dal primo:

```bash
id -u
id -g
stat -c '%u:%g %n' /path/to/pi-ownership-test/owner-check.txt
```

Il container mostra `0:0` per una directory di prova ordinaria. L'host deve
mostrare il proprio UID e GID primario mentre la shell è ancora aperta: la
verifica riguarda così il momento della creazione del file.

Aprire `pi shell` in un altro progetto temporaneo e ripetere la verifica.
Chiudere una sessione deve lasciare utilizzabile l'altra; l'uscita dall'ultima
deve fermare l'istanza. Avviare anche Pi, chiedergli di creare e modificare un
file di prova e verificarlo dall'host mentre Pi è aperto. Controllare `pi list`,
autenticazione ordinaria, aggiornamento delle impostazioni e disponibilità di
`uv` e `ruff`. Verificare la scrittura delle credenziali quando si rinnova
l'autenticazione, mantenendone riservato il contenuto. Una sessione interrotta può
lasciare un device da esaminare; i nuovi file hanno già il proprietario host
mappato.

### Rollback

Terminare le sessioni, rimuovere i device di progetto confermati residui e
arrestare l'istanza. Impostare `migration_backup` sul percorso salvato sopra,
quindi ripristinare configurazione originale e launcher corrispondente:

```bash
incus config edit local:pi-sandbox < "$migration_backup/pi-sandbox.yaml"
install -m 644 "$migration_backup/pi.sh" "$HOME/.config/aliases.d/pi.sh"
```

Aprire un terminale Zsh nuovo prima di avviare Pi. La configurazione salvata
ripristina il precedente `raw.idmap`, incluso il valore vuoto, e i device
originari. La successiva partenza applica quella mappa. Anche il backup prodotto
dallo script può essere usato con `incus config edit`.

Se occorre recuperare il filesystem dell'istanza, ripristinare a istanza ferma
lo snapshot con
`incus snapshot restore local:pi-sandbox before-host-user-mapping`.
L'operazione elimina le modifiche al filesystem interno successive allo
snapshot. Ripristinare `/etc/pi` dal suo archivio separato solo se anche quei
file richiedono recupero: lo snapshot esclude i file montati dall'host.
Conservare le nuove allocazioni subordinate finché possano essere necessarie
ad altre istanze.

### Verifica della rete

```bash
incus start local:pi-sandbox
incus exec local:pi-sandbox -- ip -4 addr show eth0
incus exec local:pi-sandbox -- curl -I https://github.com
```

Il container deve ricevere un IPv4 nella subnet `10.240.0.0/24`. Eseguire la
verifica partendo dall'istanza ferma e arrestarla al termine quando nessuna
sessione la sta usando.

### Persistenza e sicurezza

`/root/.pi/agent`, `/root/.local`, `/usr/local` e `/opt` rimangono persistenti.
Root nel container corrisponde al proprio UID/GID ordinario sull'host.
Mantenere l'istanza unprivileged, con `security.privileged` disabilitato e i socket
Docker/Incus fuori dal container. I percorsi dei progetti si riferiscono all'host
locale perché script e launcher usano esplicitamente `local:pi-sandbox`.

Root conserva i privilegi amministrativi dentro il container. Mappandolo su un
account host reale ne assume l'identità dove i confini di namespace e mount
consentono l'accesso. Le sessioni condividono l'istanza e possono accedere agli
altri progetti montati. Questa configurazione è destinata a un solo utente host
fidato.

### Rebuild

La ricostruzione dell'immagine è separata dalla modifica della mappatura utente.
Ricreare l'istanza elimina strumenti installati e stato interno, salvo recupero
da backup. Dopo una ricreazione intenzionale, riapplicare i device delle
credenziali, eseguire `configure-incus-user.sh` e usare il launcher aggiornato.
I workspace vengono creati per ogni sessione.

### Riferimenti implementativi

- [Mappature ID personalizzate Incus](https://linuxcontainers.org/incus/docs/main/userns-idmap/#custom-idmaps)
- [Device disco Incus e shifting](https://linuxcontainers.org/incus/docs/main/reference/devices_disk/)
- [Backup delle istanze Incus](https://linuxcontainers.org/incus/docs/main/howto/instances_backup/)
- [Installazione Ruff](https://docs.astral.sh/ruff/installation/)
- [Installazione tool con uv](https://docs.astral.sh/uv/guides/tools/)
