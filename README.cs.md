# Telegram Marketing Agent

🇬🇧 *English version: [README.md](README.md)*

Self-hostovaný multiagentní marketingový asistent pro malý podnik, ovládaný celý přes **Telegram**. Píše příspěvky na sociální sítě ve stylu vaší značky, spravuje knihovnu fotek, drží třístupňovou marketingovou strategii a tvoří i spravuje placené reklamy — pohání ho Claude.

Je stavěný pro podniky, které mají **menu / katalog pojmenovaných položek** (kavárny, restaurace, pekárny, bary, food trucky apod.): příspěvky se píšou o konkrétních položkách a nahrané fotky se k nim párují.

> **Jazyk výstupu je nastavitelný.** Veškerý generovaný obsah (příspěvky, reklamy, strategie, popisy fotek) vzniká v jazyce podle proměnné `CONTENT_LANGUAGE` (výchozí `en`; přepněte na `cs`, `de`, `fr`, …). UI samotného bota je vždy anglicky.

---

## Obsah

- [Funkce](#funkce)
- [Architektura](#architektura)
- [Struktura repozitáře](#struktura-repozit%C3%A1%C5%99e)
- [Předpoklady](#p%C5%99edpoklady)
- [Konfigurace](#konfigurace)
- [Nasazení](#nasazen%C3%AD)
- [Příkazy Telegramu](#p%C5%99%C3%ADkazy-telegramu)
- [Jak funguje menu](#jak-funguje-menu)
- [Datový model Redis](#datov%C3%BD-model-redis)
- [API endpointy](#api-endpointy)
- [Podpora](#podpora)
- [Licence](#licence)

---

## Funkce

**Organické příspěvky**
- Denní příspěvek generuje cron v hodinu `DAILY_POST_HOUR` (UTC) a pošle ho do Telegramu se schvalovacím flow.
- Schvalovací tlačítka: ✅ Approve / 🔄 Regenerate / ✏️ Edit.
- Schválené příspěvky se ukládají a slouží jako příklady stylu pro další.
- Copywriter se drží **výhradně položek a složení z `data/menu.md`** — nikdy si nevymýšlí položky ani ingredience.

**Knihovna fotek**
- Pošlete fotku → otaguje ji vision model → `{description, tags, menu_item, menu_candidates, orientation, mood, suitable_for}`.
- Po rozpoznání bot nabídne výběr položky z menu (tlačítka kandidátů) + 🚫 None / ✏️ Type manually / ⬅️ Back.
- Potvrzení ✅ Approve, nebo úprava tagů / popisu / položky.
- Časem se učí váš slovník (tagy + ukázky popisů).
- Při generování příspěvku se vhodná fotka vybere automaticky (nejdřív levná textová shoda, pak model).

**Strategie (třístupňová)**
- `/strategy` zobrazí uloženou strategii s tlačítky úprav.
- Generování/úprava: 💾 Save / 🔄 Regenerate / ✏️ Edit whole / 📑 By section (úprava po sekcích s počítadlem „Done X/Y").
- Dva sloty: dlouhodobá strategie (bez expirace) a měsíční plán (~45 dní). Měsíční plán se generuje tak, aby naplňoval dlouhodobý.

**Reklamy (Facebook / Instagram / Google)**
- `/ad` → vyberte platformu → napište brief → dostanete reklamu ve formátu platformy (FB/IG: hlavní text + nadpis + popis + CTA + foto; Google: 5 nadpisů / 3 popisky / klíčová slova) plus návrh nastavení kampaně.
- Reklamní tým: 🔬 Review & improve, 📊 Optimize by results.

**Knihovna reklam (`/ads`)**
- Schválení reklamy ji uloží do knihovny (status `active`).
- Seznam aktivních + přepínač do archivu, 📈 Compare results.
- Akce u reklamy: 📊 Add data & review, 🔬 Improve, ✏️ Edit, 📦 Archive / ♻️ Activate, 🗑 Delete.
- Porovnání seřadí reklamy s reálnými výsledky a ukáže, co fungovalo a co příště jinak (potřebuje ≥2 reklamy s daty).

---

## Architektura

Tři Docker kontejnery nasaditelné jako jeden stack:

- **`marketing_telegram`** — `telegram-bot/bot.py`: Telegram bot (python-telegram-bot) + malý FastAPI server (`/notify`, port 8080) pro cron notifikace.
- **`marketing_agents`** — `agents/main.py`: FastAPI (port 8000) + APScheduler cron (denní post) + `agents/agents.py` (veškerá logika: orchestrátor, agenti, knihovna fotek, reklamy, strategie).
- **`marketing_redis`** — úložiště stavu.

Bot komunikuje s agents službou přes HTTP; agents služba volá z cronu botův endpoint `/notify`.

### Modely (přes env, výchozí hodnoty v `agents.py`)

| Proměnná | Výchozí | Použití |
|---|---|---|
| `LONGTERM_MODEL` | `claude-opus-4-8` | Dlouhodobá strategie |
| `STRATEGIC_MODEL` | `claude-sonnet-4-6` | Měsíční plán |
| `EXECUTION_MODEL` | `claude-haiku-4-5-20251001` | Příspěvky, klasifikace, tagování fotek |
| `AD_MODEL` | = `STRATEGIC_MODEL` | Reklamy + hodnocení/porovnání |

---

## Struktura repozitáře

```
docker-compose.yml
.env.example          # šablona tajných klíčů + profilu podniku (zkopírovat na .env)
.gitignore
README.md / README.cs.md
BACKLOG.md            # backlog nápadů
data/menu.md          # MENU — zdroj pravdy pro položky
agents/
  Dockerfile
  requirements.txt
  main.py             # FastAPI endpointy + cron
  agents.py           # logika
telegram-bot/
  Dockerfile
  requirements.txt
  bot.py              # Telegram bot + /notify server
```

---

## Předpoklady

- Docker + Docker Compose (nebo Portainer).
- **Anthropic API klíč** — https://console.anthropic.com/
- **Token Telegram bota** — vytvořte bota přes [@BotFather](https://t.me/BotFather).
- Vaše **číselné Telegram ID** — zjistíte u [@userinfobot](https://t.me/userinfobot). Tím se omezí, kdo smí bota používat.

---

## Konfigurace

1. Zkopírujte `.env.example` na `.env` (nebo nastavte stejné proměnné v Portaineru).
2. Vyplňte `ANTHROPIC_API_KEY`, `TELEGRAM_BOT_TOKEN` a `TELEGRAM_ALLOWED_USER_IDS` (oddělené čárkou; prázdné = kdokoli).
3. Nastavte `CONTENT_LANGUAGE` (`en`, `cs`, …).
4. Vyplňte profil `BUSINESS_*` — vstupuje do kontextu pro generování.
5. Upravte `data/menu.md` na své reálné menu (názvy položek v `**tučném**`).

Soubor `.env` se **nikdy** necommituje (je v `.gitignore`).

---

## Nasazení

### Docker Compose (terminál)

```bash
cp .env.example .env      # pak upravte .env
docker compose build
docker compose up -d
```

### Portainer (Git stack)

1. Vytvořte **Stack** z tohoto Git repozitáře.
2. Doplňte proměnné prostředí (z `.env.example`) v sekci env stacku.
3. Nasaďte. Pro aktualizaci později použijte **Pull and redeploy** (volbu „Re-pull image" nechte **vypnutou** — image se buildí lokálně).

Pro hosty s přístupem do terminálu je přibalený `deploy.sh`.

---

## Příkazy Telegramu

| Příkaz | Co dělá |
|---|---|
| `/start` | Uvítání a nápověda |
| `/strategy` | Zobrazí aktuální strategii (a úprava po částech) |
| `/ad` | Vytvoří reklamu pro Facebook, Instagram nebo Google |
| `/ads` | Knihovna reklam (úpravy, data, archiv) |
| `/log` | Posledních 5 vygenerovaných příspěvků |

M�žete také poslat volný text se zadáním („Napiš příspěvek o našem novém letním nápoji") nebo **fotku** (otaguje se a uloží do knihovny).

---

## Jak funguje menu

`data/menu.md` je jediný zdroj pravdy. Cokoli obalené `**dvojitými hvězdičkami**` se bere jako název položky menu. Celý soubor je součástí kontextu pro AI, takže copywriter používá jen položky a ingredience, které tam opravdu jsou, a nahrané fotky se k těmto názvům párují.

---

## Datový model Redis

```
mktg:post:pending:{id}        # rozpracovaný příspěvek/reklama (reklamy mají i 'platform')
mktg:posts:approved           # schválené příspěvky (příklady stylu, max 10)
mktg:posts:log                # log příspěvků
mktg:strategy:longterm        # dlouhodobá strategie (bez expirace)
mktg:strategy:month           # měsíční plán (~45 dní)
mktg:strategy:pending:{id}    # rozpracovaná strategie (vč. done:[])
mktg:strategy:history
mktg:photo:pending:{id}       # fotka po tagování (vč. menu_candidates)
mktg:photo:{id}               # potvrzená fotka
mktg:photo:index              # index fotek
mktg:photo:vocab:tags         # naučené tagy
mktg:photo:vocab:examples     # ukázky popisů
mktg:ads:log                  # log generování reklam
mktg:ad:{id}                  # reklama v knihovně
mktg:ad:index                 # pořadí reklam (max 200)
```

---

## API endpointy

Agents služba (port 8000) vystavuje mimo jiné:

```
/health  /run
/post/regenerate  /post/approve
/ad/generate  /ad/optimize
/ads/list  /ads/get  /ads/metrics  /ads/edit  /ads/optimize  /ads/status  /ads/delete  /ads/compare
/photo/ingest  /photo/update_tags  /photo/update_desc  /photo/update_item  /photo/get  /photo/pick_item  /photo/confirm
/strategy/sections  /strategy/section  /strategy/edit_section  /strategy/mark_done
/strategy/regenerate  /strategy/approve  /strategy/edit_saved
```

Bot navíc běží `/notify` + `/health` na portu 8080 (volá ho cron z agents služby).

---

## Podpora

Pokud je vám projekt užitečný, můžete ho podpořit:

[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20A%20Coffee-support-yellow)](https://www.buymeacoffee.com/YOUR-USERNAME)

> Nahraďte `YOUR-USERNAME` (zde i v `.github/FUNDING.yml`) svým Buy Me a Coffee jménem.

---

## Licence

[MIT](LICENSE) — volně k použití, úpravě i šíření. Postaveno s [Claude](https://www.anthropic.com/claude) od Anthropic.
