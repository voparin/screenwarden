// Names come from the devices, so page content is only ever built from text
// nodes, never from HTML strings.

const $ = (selector, root = document) => root.querySelector(selector);
const TIME_ZONE = Intl.DateTimeFormat().resolvedOptions().timeZone || "Europe/Budapest";
const REFRESH_MS = 60_000;
const ONLINE_MS = 3 * 60_000;
const GENERIC_ERROR = "Valami nem sikerült. Próbáld újra.";

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((child) => child != null));
  return node;
}

// --- Session -----------------------------------------------------------------

const session = {
  get access() { return localStorage.getItem("sw_access"); },
  get refresh() { return localStorage.getItem("sw_refresh"); },
  save(tokens) {
    localStorage.setItem("sw_access", tokens.access_token);
    if (tokens.refresh_token) localStorage.setItem("sw_refresh", tokens.refresh_token);
  },
  clear() {
    localStorage.removeItem("sw_access");
    localStorage.removeItem("sw_refresh");
  },
};

// --- API ---------------------------------------------------------------------

class ApiError extends Error {
  constructor(status, message, detail) {
    super(message);
    this.status = status;
    this.detail = detail; // the server's own words, to look up a translation by
  }
}

// The free server sleeps when idle and needs up to a minute to answer again.
let slowRequests = 0;
async function send(path, options, quiet = false) {
  let slow = false;
  const slowTimer = quiet ? null : setTimeout(() => {
    slow = true;
    slowRequests += 1;
    $("#waking").hidden = false;
  }, 3000);
  try {
    return await fetch(path, { ...options, cache: "no-store", signal: AbortSignal.timeout(90_000) });
  } catch {
    throw new ApiError(0, "Nem érem el a szervert. Ellenőrizd az internetet, és próbáld újra.");
  } finally {
    clearTimeout(slowTimer);
    if (slow) slowRequests -= 1;
    $("#waking").hidden = slowRequests === 0;
  }
}

const jsonBody = (method, body) => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: body && JSON.stringify(body),
});

let refreshing = null;
function refreshSession() {
  refreshing ??= (async () => {
    const response = await send("/auth/refresh", jsonBody("POST", { refresh_token: session.refresh }));
    if (response.status === 401) return false;
    if (!response.ok) throw new ApiError(response.status, GENERIC_ERROR);
    session.save(await response.json());
    return true;
  })().finally(() => { refreshing = null; });
  return refreshing;
}

async function api(method, path, body, quiet) {
  const attempt = () => {
    const options = jsonBody(method, body);
    options.headers.Authorization = `Bearer ${session.access}`;
    return send(path, options, quiet);
  };
  let response = await attempt();
  if (response.status === 401 && session.refresh && await refreshSession()) response = await attempt();
  if (response.status === 401) {
    session.clear();
    showAuth("Lejárt a belépésed, lépj be újra.");
    throw new ApiError(401, "Lejárt a belépésed.");
  }
  if (!response.ok) {
    const problem = await response.json().catch(() => null);
    throw new ApiError(response.status, GENERIC_ERROR, problem?.detail);
  }
  return response.json();
}

// --- Formatting --------------------------------------------------------------

function duration(seconds) {
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);
  if (!hours) return `${minutes} perc`;
  return minutes % 60 ? `${hours} óra ${minutes % 60} perc` : `${hours} óra`;
}

// The API sends UTC timestamps without a zone marker.
const parseUtc = (text) => new Date(/(Z|[+-]\d\d:\d\d)$/.test(text) ? text : `${text}Z`);

const isOnline = (device) => device.last_seen_at && Date.now() - parseUtc(device.last_seen_at) < ONLINE_MS;

function lastSeen(device) {
  if (!device.last_seen_at) return "Még nem jelentkezett";
  const date = parseUtc(device.last_seen_at);
  if (isOnline(device)) return "Most elérhető";
  return `Utoljára: ${date.toLocaleString("hu-HU", { dateStyle: "medium", timeStyle: "short" })}`;
}

// --- Dialogs -----------------------------------------------------------------

function showError(root, message) {
  const box = $(".error", root);
  box.textContent = message ?? "";
  box.hidden = !message;
}

function openDialog(id, who) {
  const dialog = $(id);
  showError(dialog, null);
  const label = $(".who", dialog);
  if (label) label.textContent = who;
  dialog.showModal();
  return dialog;
}

for (const button of document.querySelectorAll("[data-close]")) {
  button.addEventListener("click", () => button.closest("dialog").close());
}

// Runs one submit at a time and shows what went wrong next to the form.
function onSubmit(form, action) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("button:not([type=button])", form);
    if (button.disabled) return;
    button.disabled = true;
    showError(form, null);
    try {
      await action(Object.fromEntries(new FormData(form)));
    } catch (error) {
      showError(form, error instanceof ApiError ? error.message : GENERIC_ERROR);
      if (!(error instanceof ApiError)) console.error(error);
    } finally {
      button.disabled = false;
    }
  });
}

// --- Sign in -----------------------------------------------------------------

let signingUp = false;

function setAuthMode(signup) {
  signingUp = signup;
  const title = signup ? "Regisztráció" : "Belépés";
  $("#auth-title").textContent = title;
  $("#auth-submit").textContent = title;
  $("#auth-switch").textContent = signup ? "Van már fiókom, belépek" : "Nincs még fiókom, regisztrálok";
  $("#password-hint").hidden = !signup;
  const password = $("#auth-form").elements.password;
  password.autocomplete = signup ? "new-password" : "current-password";
  if (signup) password.minLength = 10;
  else password.removeAttribute("minlength");
  showError($("#auth-form"), null);
}

function showAuth(notice) {
  for (const dialog of document.querySelectorAll("dialog[open]")) dialog.close();
  $("#home").hidden = true;
  $("#devices").replaceChildren();
  home = null;
  nintendo = null;
  $("#auth").hidden = false;
  $("#auth-notice").textContent = notice ?? "";
  $("#auth-notice").hidden = !notice;
}

$("#auth-switch").addEventListener("click", () => setAuthMode(!signingUp));

onSubmit($("#auth-form"), async ({ email, password }) => {
  const credentials = { email: email.trim().toLowerCase(), password };
  const response = await send(signingUp ? "/auth/signup" : "/auth/login", jsonBody("POST", credentials));
  if (!response.ok) {
    throw new ApiError(response.status, {
      401: "Hibás e-mail-cím vagy jelszó.",
      409: "Ezzel az e-mail-címmel már van fiók. Lépj be.",
      429: "Túl sok próbálkozás. Várj egy percet.",
    }[response.status] ?? GENERIC_ERROR);
  }
  session.save(await response.json());
  $("#auth-form").reset();
  setAuthMode(false);
  showHome();
});

$("#logout").addEventListener("click", () => {
  session.clear();
  showAuth();
});

// --- Devices -----------------------------------------------------------------

function showHome() {
  $("#auth").hidden = true;
  $("#home").hidden = false;
  $("#load-error").hidden = true;
  $("#devices").replaceChildren(el("p", { className: "muted", textContent: "Betöltés…" }));
  loadDevices();
}

let home = null; // what is on the page: the children and the devices
let nintendo = null;

let latestLoad = 0;
async function loadDevices() {
  const load = ++latestLoad;
  const token = session.refresh;
  const stale = () => load !== latestLoad || token !== session.refresh;
  try {
    const [children, devices] = await Promise.all([api("GET", "/children"), api("GET", "/devices")]);
    await Promise.all(devices.map(async (device) => {
      device.users = await api("GET", `/devices/${device.id}/users`);
      if (!device.connected) return;
      await Promise.all(device.users.map(async (user) => {
        user.today = await api("GET", `/users/${user.id}/today?tz=${encodeURIComponent(TIME_ZONE)}`);
      }));
    }));
    if (stale()) return;
    home = [children, devices];
    renderHome(...home);
    $("#load-error").hidden = true;
    loadNintendo();
  } catch (error) {
    if (stale() || error.status === 401) return;
    if (!(error instanceof ApiError)) console.error(error);
    $("#load-error").textContent = `Nem sikerült frissíteni. ${error instanceof ApiError ? error.message : GENERIC_ERROR}`;
    $("#load-error").hidden = false;
  }
}

// On its own, because Nintendo may take its time
async function loadNintendo() {
  const token = session.refresh;
  let answer;
  try {
    // Quiet: it is Nintendo that is slow, not our server waking up
    answer = await api("GET", `/nintendo?tz=${encodeURIComponent(TIME_ZONE)}`, undefined, true);
  } catch (error) {
    if (!(error instanceof ApiError)) console.error(error);
    if (nintendo || error.status === 401) return; // what is shown stays, and the next round tries again
    answer = { failed: true };
  }
  if (token !== session.refresh || !home) return;
  nintendo = answer;
  renderHome(...home);
}

let children = [];

function renderHome(kids, devices) {
  children = kids;
  $("#add-child").classList.toggle("primary", !children.length);
  devices.sort((a, b) => b.connected - a.connected || a.name.localeCompare(b.name, "hu"));
  const known = new Set(children.map((child) => child.id));
  // A shared computer appears under each child, with that child's user only
  const cards = (belongs) => devices.flatMap((device) => {
    const users = device.users.filter(belongs);
    return users.length || (!device.users.length && belongs(device)) ? [deviceCard(device, users)] : [];
  });
  const waiting = (child) => devices.some((device) => device.connected && device.child_id === child.id
    && device.users.some((user) => !known.has(user.child_id)));
  const blocks = children.map((child) => kidBlock(child, [
    ...cards((item) => item.child_id === child.id),
    ...(nintendo?.consoles ?? []).flatMap((console) => {
      const players = console.players.filter((player) => player.child_id === child.id);
      return players.length ? [consoleCard(console, players)] : [];
    }),
  ], waiting(child)));
  const unassigned = cards((item) => !known.has(item.child_id));
  if (!children.length) {
    blocks.push(el("p", { className: "notice", textContent: unassigned.length
      ? "Add hozzá a gyereket az alábbi gombbal, utána hozzá tudod rendelni az eszközeit."
      : "Először add hozzá a gyereket az alábbi gombbal, utána párosíthatod az eszközeit." }));
  }
  if (unassigned.length) {
    blocks.push(el("section", { className: "kid" },
      el("h2", { textContent: "Még nincs gyerekhez rendelve" }), ...unassigned));
  }
  if (children.length && nintendo && (nintendo.connected || nintendo.available || nintendo.failed)) blocks.push(nintendoBlock());
  $("#devices").replaceChildren(...blocks);
}

function kidBlock(child, cards, waiting) {
  return el("section", { className: "kid" },
    el("div", { className: "kid-head" },
      el("h2", { textContent: child.name }),
      el("div", { className: "actions" },
        button("Átnevezés", () => openChild(child), "link", child.name),
        button("Eszköz hozzáadása", () => openPairing(child), cards.length || waiting ? "" : "primary", child.name))),
    ...(cards.length ? cards : [
      el("p", { className: "notice", textContent: waiting
        ? "A párosított eszközén több felhasználó is lehet. Lejjebb válaszd ki, melyik az övé, és rendeld hozzá."
        : "Még nincs eszköze. Párosítsd a gépét, telefonját vagy tabletjét." }),
    ]));
}

function deviceCard(device, users) {
  const status = device.connected ? lastSeen(device) : "Leválasztva";
  const card = el("section", { className: "device" },
    el("div", { className: "device-head" },
      el("div", {},
        el("h3", { textContent: device.name }),
        el("p", { className: "muted", textContent: status })),
      device.connected ? button("Leválasztás", () => openDisconnect(device), "link", device.name) : null));
  if (device.connected && !users.length) {
    card.append(el("p", {
      className: "muted",
      textContent: "Párosítva, de még nem küldött adatot. Bekapcsolt eszköznél ez egy-két perc.",
    }));
  }
  card.append(...users.map((user) => childBlock(device, user)));
  if (device.connected && device.version) card.append(versionLine(device));
  return card;
}

// What updater.py and update.py report
const UPDATE_ERRORS = {
  "the download took too long": "túl sokáig tartott a letöltés",
  "the new version could not be downloaded or installed": "nem sikerült letölteni vagy telepíteni az új verziót",
  "the new version did not start": "az új verzió nem indult el",
  "the new version did not reach the server": "az új verzió nem érte el a szervert",
  "the update could not be started": "nem sikerült elindítani a frissítést",
  "not installed with the installer": "a programot nem a telepítő paranccsal telepítették",
  "not a newer version": "ez a verzió nem újabb a mostaninál",
};

function versionLine(device) {
  const line = el("div", { className: "version muted" }, el("span", { textContent: `Verzió: ${device.version}` }));
  const { update, update_available: available } = device;
  if (update) {
    line.append(el("span", { textContent: update.overdue
      ? `A(z) ${update.version} frissítése még nem készült el. Ha a gép ki van kapcsolva, bekapcsolás után frissül.`
      : isOnline(device) ? `Frissítés a(z) ${update.version} verzióra, pár perc.`
        : `A gép bekapcsolása után frissül a(z) ${update.version} verzióra.` }));
  } else if (device.update_error === "the installed version does not work") {
    line.append(el("span", { className: "warning", textContent: "A gépre telepített verzió nem működik jól. Futtasd újra a telepítő parancsot a gépen." }));
  } else if (device.update_error) {
    line.append(el("span", { className: "warning", textContent: `Nem sikerült a frissítés, a régi verzió fut tovább. Ok: ${UPDATE_ERRORS[device.update_error] ?? device.update_error}.` }));
  }
  if (available && (!update || update.overdue)) {
    line.append(button(update || device.update_error ? "Frissítés újra" : `Frissítés erre: ${available}`,
      (event) => startUpdate(device, event.currentTarget), "", device.name));
  }
  return line;
}

async function startUpdate(device, pressed) {
  pressed.disabled = true;
  try {
    await api("POST", `/devices/${device.id}/update`);
  } catch (error) {
    if (error.status === 401) return;
    pressed.disabled = false;
    $("#load-error").textContent = `Nem sikerült elindítani a frissítést. ${error instanceof ApiError ? error.message : GENERIC_ERROR}`;
    $("#load-error").hidden = false;
    return;
  }
  loadDevices();
}

function button(text, onClick, className = "", context = "") {
  const node = el("button", { type: "button", textContent: text, className });
  if (context) node.setAttribute("aria-label", `${text}: ${context}`);
  node.addEventListener("click", onClick);
  return node;
}

function childBlock(device, user) {
  const who = `${user.username}, ${device.name}`;
  const block = el("div", { className: "child" }, el("h4", { textContent: user.username }));
  const history = button("Előzmények", () => openHistory(user, who), "", who);
  const assigned = children.some((child) => child.id === user.child_id);
  const assign = children.length > (assigned ? 1 : 0)
    ? button(assigned ? "Áthelyezés" : "Gyerekhez rendelés", () => openAssign(user, who), assigned ? "" : "primary", who)
    : null;
  if (!device.connected) {
    block.append(el("div", { className: "actions" }, history, assign));
    return block;
  }

  const today = user.today;
  if (today.daily_limit_minutes == null) {
    block.append(
      el("p", { className: "remaining", textContent: duration(today.total_seconds) }),
      el("p", { className: "muted", textContent: "Ennyi a mai használat. Itt még nem állítottál be limitet, az eszköz a sajátját használja." }));
  } else {
    const allowed = today.daily_limit_minutes * 60 + today.extra_seconds + today.pending_extra_seconds;
    const over = today.remaining_seconds === 0;
    block.classList.toggle("over", over);
    const fill = el("span");
    fill.style.width = `${Math.min(100, (today.total_seconds / allowed) * 100)}%`;
    const meter = el("div", { className: "meter" }, fill);
    meter.setAttribute("aria-hidden", "true");
    block.append(
      el("p", { className: "remaining", textContent: over ? "Lejárt a mai idő" : `${duration(today.remaining_seconds)} maradt` }),
      meter,
      el("p", { className: "muted", textContent: `Ma eddig ${duration(today.total_seconds)}, a keret ${duration(allowed)}.` }));
  }
  const extra = [];
  if (today.extra_seconds) extra.push(`Extra idő ma: ${duration(today.extra_seconds)}.`);
  if (today.pending_extra_seconds) extra.push(`${duration(today.pending_extra_seconds)} extra idő még úton van az eszközre.`);
  if (extra.length) block.append(el("p", { className: "muted", textContent: extra.join(" ") }));

  if (today.current_app) block.append(el("p", { textContent: `Most: ${today.current_app}` }));
  const top = (today.apps ?? []).filter((app) => app.seconds >= 60).slice(0, 3);
  if (top.length) {
    block.append(el("p", { className: "muted", textContent: `${device.platform === "linux" ? "Ma futott" : "Legtöbbet ma"}: ${top.map((app) => `${app.name} (${duration(app.seconds)})`).join(", ")}.` }));
  }

  block.append(el("div", { className: "actions" },
    button("Extra idő", () => openGrant(user, who), "", who),
    button("Limit", () => openLimit(user, who), "", who),
    today.has_apps ? button("Alkalmazások", () => openApps(device, user, who), "", who) : null,
    history,
    assign));
  return block;
}

// --- Nintendo ----------------------------------------------------------------

const NINTENDO_ERRORS = {
  expired: "A belépés lejárt vagy visszavontad. Kösd össze újra.",
  refused: "A Nintendo megtagadta a hozzáférést. Próbáld újra összekötni.",
  outdated: "A Nintendo megváltoztatta a szolgáltatását, a ScreenWardent kell hozzá frissíteni.",
  "too many requests": "A Nintendo most túl soknak találja a kéréseket, egy óra múlva próbáljuk újra.",
  unreachable: "A Nintendo most nem érhető el, később magától újra próbáljuk.",
  unexpected: "A Nintendo olyan választ adott, amit nem értünk. Később magától újra próbáljuk.",
  "login too old": "Ez a link egy korábbi belépésből való, vagy túl sok idő telt el. Zárd be ezt az ablakot, és kezdd újra.",
  "wrong link": "Ez nem a jó link. A „Select this person” gomb linkjét másold ki, teljes egészében.",
  "link refused": "A Nintendo nem fogadta el a linket, lehet, hogy már lejárt. Zárd be ezt az ablakot, és kezdd újra.",
};

// While connecting nothing is tried again by itself
const CONNECT_ERRORS = {
  ...NINTENDO_ERRORS,
  "too many requests": "A Nintendo most túl soknak találja a kéréseket. Várj egy órát, és kezdd újra.",
  unreachable: "A Nintendo most nem érhető el. Próbáld újra egy kicsit később.",
  unexpected: "A Nintendo olyan választ adott, amit nem értünk. Zárd be ezt az ablakot, és kezdd újra.",
};

const minutes = (count) => duration(count * 60);
const clock = (count) => `${Math.floor(count / 60) % 24}:${String(count % 60).padStart(2, "0")}`;

// The limit counts for the whole console, whoever plays
function consoleLines(console) {
  const error = NINTENDO_ERRORS[console.error ?? nintendo.error];
  if (console.minutes == null) {
    return el("p", { className: error ? "warning" : "muted", textContent: `A mai adatokat nem ismerjük. ${error
      ?? "A konzol ma még nem jelentkezett a Nintendónál. Ha ma nem használták, ez rendben van."}` });
  }
  const lines = error ? [`Ez nem a legfrissebb állapot. ${error}`] : [];
  if (console.limit_minutes != null) {
    lines.push(`A konzolon ma összesen ${minutes(console.minutes)} ment el a közös ${minutes(console.limit_minutes)} keretből.`);
  } else {
    lines.push(`A konzolon ma összesen ${minutes(console.minutes)}, napi limit most nincs.`);
  }
  if (console.unknown_minutes) lines.push(`Ebből ${minutes(console.unknown_minutes)} játékosát a Nintendo nem mondja meg.`);
  if (console.remaining_minutes != null) lines.push(`Még ${minutes(console.remaining_minutes)} maradt.`);
  if (console.bedtime != null) lines.push(`Lefekvés: ${clock(console.bedtime)}.`);
  return el("p", { className: error ? "warning" : "muted", textContent: lines.join(" ") });
}

function consoleHead(console) {
  const updated = console.updated_at && new Date(console.updated_at * 1000)
    .toLocaleString("hu-HU", { dateStyle: "medium", timeStyle: "short" });
  return el("div", { className: "device-head" }, el("div", {},
    el("h3", { textContent: console.name }),
    el("p", { className: "muted", textContent: updated ? `Nintendo, adatok: ${updated}` : "Nintendo" })));
}

function consoleCard(console, players) {
  return el("section", { className: "device" }, consoleHead(console), ...players.map((player) => {
    const games = player.games.slice(0, 3).map((game) => `${game.name} (${minutes(game.minutes)})`);
    return el("div", { className: "child" },
      el("h4", { textContent: player.name }),
      el("p", { className: "remaining", textContent: player.minutes == null ? "Nincs mai adat" : player.minutes ? `Ma ${minutes(player.minutes)}` : "Ma nem játszott" }),
      games.length ? el("p", { className: "muted", textContent: `Legtöbbet ma: ${games.join(", ")}.` }) : null,
      consoleLines(console));
  }));
}

function nintendoBlock() {
  const block = el("section", { className: "kid" }, el("div", { className: "kid-head" },
    el("h2", { textContent: "Nintendo" }),
    nintendo.connected ? button("Leválasztás", openNintendoDisconnect, "link", "Nintendo") : null));
  if (nintendo.failed) {
    block.append(el("p", { className: "notice", textContent: "A Nintendo adatait most nem sikerült betölteni. Egy perc múlva újra próbáljuk." }));
    return block;
  }
  if (!nintendo.connected) {
    block.append(
      el("p", { className: "muted", textContent: "Ha a Switchen be van állítva a szülői felügyelet, itt is láthatod, ki mennyit játszott." }),
      el("div", { className: "actions" }, button("Nintendo összekötése", openNintendo)));
    return block;
  }
  if (nintendo.error) {
    block.append(el("div", { className: "notice" },
      el("p", { className: "warning", textContent: NINTENDO_ERRORS[nintendo.error] ?? GENERIC_ERROR }),
      ["expired", "refused"].includes(nintendo.error) && nintendo.available
        ? button("Összekötés újra", openNintendo) : null));
  } else if (nintendo.available && nintendo.consoles.some((console) => console.error === "refused")) {
    block.append(el("div", { className: "actions" }, button("Összekötés újra", openNintendo)));
  } else if (nintendo.pending) {
    block.append(el("p", { className: "muted", textContent: "Még várjuk az adatokat a Nintendótól, ez eltarthat pár percig…" }));
  } else if (!nintendo.consoles.length) {
    block.append(el("p", { className: "notice", textContent: "Ennél a fióknál nincs konzol. Azzal a fiókkal kösd össze, amelyikkel a szülői felügyeletet kezeled." }));
  }
  block.append(...nintendo.consoles.map((console) => {
    const card = el("section", { className: "device" }, consoleHead(console), consoleLines(console));
    if (!console.players.length && console.minutes != null) {
      card.append(el("p", { className: "muted", textContent: "Az elmúlt napokban senki nem játszott rajta." }));
    }
    card.append(...console.players.map((player) => {
      const child = children.find((one) => one.id === player.child_id);
      return el("div", { className: "player" },
        el("span", { textContent: `${player.name}: ${child?.name ?? "még nincs gyerekhez rendelve"}` }),
        button(child ? "Áthelyezés" : "Gyerekhez rendelés", () => openPlayer(player, console), "", player.name));
    }));
    return card;
  }));
  return block;
}

let nintendoLogin = null;

async function openNintendo() {
  nintendoLogin = null;
  const dialog = openDialog("#nintendo-dialog");
  $("form", dialog).reset();
  const link = $("#nintendo-login");
  link.removeAttribute("href");
  const mine = nintendoLogin = {};
  try {
    const answer = await api("POST", "/nintendo/login");
    if (nintendoLogin !== mine) return;
    if (!answer.login_url.startsWith("https://accounts.nintendo.com/")) throw new Error("Unexpected login address");
    mine.login = answer.login;
    link.href = answer.login_url;
  } catch (error) {
    if (nintendoLogin !== mine) return;
    showError(dialog, error instanceof ApiError ? error.message : GENERIC_ERROR);
  }
}

onSubmit($("#nintendo-dialog form"), async ({ link }) => {
  if (!nintendoLogin?.login) throw new ApiError(0, "Előbb lépj be a Nintendo oldalán.");
  try {
    await api("POST", "/nintendo", { login: nintendoLogin.login, link });
  } catch (error) {
    if (error.status === 429) throw new ApiError(429, "Túl sok próbálkozás. Várj egy percet.");
    throw CONNECT_ERRORS[error.detail] ? new ApiError(error.status, CONNECT_ERRORS[error.detail]) : error;
  }
  $("#nintendo-dialog form").reset();
  $("#nintendo-dialog").close();
  nintendo = { available: true, connected: true, pending: true, error: null, consoles: [] };
  if (home) renderHome(...home);
  loadDevices();
});

function openPlayer(player, console) {
  target = player;
  const select = $("form", openDialog("#player-dialog", `${player.name}, ${console.name}`)).elements.child_id;
  select.replaceChildren(
    ...children.map((child) => el("option", { value: child.id, textContent: child.name })),
    el("option", { value: "", textContent: "Egyik sem" }));
  if (children.some((child) => child.id === player.child_id)) select.value = player.child_id;
}

onSubmit($("#player-dialog form"), async ({ child_id }) => {
  await api("PUT", `/nintendo/players/${encodeURIComponent(target.id)}`, { child_id: child_id || null });
  $("#player-dialog").close();
  loadDevices();
});

function openNintendoDisconnect() {
  openDialog("#nintendo-disconnect-dialog");
}

onSubmit($("#nintendo-disconnect-dialog form"), async () => {
  await api("DELETE", "/nintendo");
  $("#nintendo-disconnect-dialog").close();
  loadDevices();
});

// --- Children ----------------------------------------------------------------

let target = null;

function openChild(child) {
  target = child;
  const dialog = openDialog("#child-dialog");
  $("#child-title").textContent = child ? "Gyerek átnevezése" : "Gyerek hozzáadása";
  $("form", dialog).elements.name.value = child?.name ?? "";
}

$("#add-child").addEventListener("click", () => openChild(null));

onSubmit($("#child-dialog form"), async ({ name }) => {
  if (!name.trim()) throw new ApiError(422, "Írd be a gyerek nevét.");
  try {
    if (target) await api("PUT", `/children/${target.id}`, { name });
    else await api("POST", "/children", { name });
  } catch (error) {
    throw error.status === 409 ? new ApiError(409, "Ilyen nevű gyerek már van.") : error;
  }
  $("#child-dialog").close();
  loadDevices();
});

function openAssign(user, who) {
  target = user;
  const select = $("form", openDialog("#assign-dialog", who)).elements.child_id;
  select.replaceChildren(...children.map((child) => el("option", { value: child.id, textContent: child.name })));
  if (children.some((child) => child.id === user.child_id)) select.value = user.child_id;
}

onSubmit($("#assign-dialog form"), async ({ child_id }) => {
  await api("PUT", `/users/${target.id}/child`, { child_id });
  $("#assign-dialog").close();
  loadDevices();
});

// --- Extra time, limits, disconnect ------------------------------------------

function openGrant(user, who) {
  target = user;
  const dialog = openDialog("#grant-dialog", who);
  $("form", dialog).reset();
}

for (const preset of document.querySelectorAll("[data-minutes]")) {
  preset.addEventListener("click", () => {
    $("#grant-dialog form").elements.extra_minutes.value = preset.dataset.minutes;
  });
}

onSubmit($("#grant-dialog form"), async ({ extra_minutes }) => {
  await api("POST", `/users/${target.id}/grants`, { extra_minutes: Number(extra_minutes) });
  $("#grant-dialog").close();
  loadDevices();
});

function openLimit(user, who) {
  target = user;
  const fields = $("form", openDialog("#limit-dialog", who)).elements;
  fields.daily_limit_minutes.value = user.today.daily_limit_minutes ?? 120;
  fields.warning_minutes.value = user.today.warning_minutes ?? 5;
  fields.grace_minutes.value = user.today.grace_minutes ?? 5;
}

onSubmit($("#limit-dialog form"), async (values) => {
  const limits = Object.fromEntries(Object.entries(values).map(([key, value]) => [key, Number(value)]));
  await api("PUT", `/users/${target.id}/config`, limits);
  $("#limit-dialog").close();
  loadDevices();
});

function openDisconnect(device) {
  target = device;
  openDialog("#disconnect-dialog", device.name);
  const names = device.users.map((user) => user.username).join(", ");
  $("#disconnect-shared").textContent = `Ez mindenkit érint, aki ezt az eszközt használja: ${names}.`;
  $("#disconnect-shared").hidden = device.users.length < 2;
}

onSubmit($("#disconnect-dialog form"), async () => {
  await api("DELETE", `/devices/${target.id}/token`);
  $("#disconnect-dialog").close();
  loadDevices();
});

// --- History -----------------------------------------------------------------

async function openHistory(user, who) {
  target = user;
  const dialog = openDialog("#history-dialog", who);
  const body = $("#history-body");
  body.replaceChildren(el("p", { className: "muted", textContent: "Betöltés…" }));
  try {
    const rows = await api("GET", `/users/${user.id}/history`);
    if (target === user) body.replaceChildren(historyTable(rows));
  } catch (error) {
    if (target !== user) return;
    body.replaceChildren();
    showError(dialog, error instanceof ApiError ? error.message : GENERIC_ERROR);
  }
}

// --- Apps --------------------------------------------------------------------

const dayName = (day) => day.toLocaleDateString("hu-HU", { month: "short", day: "numeric", weekday: "short" });

async function openApps(device, user, who) {
  target = user;
  $("#apps-running").hidden = device.platform !== "linux";
  const dialog = openDialog("#apps-dialog", who);
  const select = $("#apps-day");
  const body = $("#apps-body");
  select.replaceChildren();
  select.disabled = true;
  body.replaceChildren(el("p", { className: "muted", textContent: "Betöltés…" }));
  try {
    const days = (await api("GET", `/users/${user.id}/history`)).filter((row) => row.apps);
    if (target !== user) return;
    select.replaceChildren(...days.map((row) =>
      el("option", { value: row.date, textContent: dayName(new Date(`${row.date}T00:00`)) })));
    select.disabled = !days.length;
    select.onchange = () => body.replaceChildren(appsTable(days.find((row) => row.date === select.value)));
    select.onchange();
  } catch (error) {
    if (target !== user) return;
    body.replaceChildren();
    showError(dialog, error instanceof ApiError ? error.message : GENERIC_ERROR);
  }
}

function appsTable(day) {
  if (!day?.apps.length) return el("p", { className: "muted", textContent: "Erről a napról nincs adat." });
  const longest = day.apps[0].seconds;
  const rows = day.apps.map((app) => {
    const fill = el("span");
    fill.style.width = `${(app.seconds / longest) * 100}%`;
    return el("tr", {},
      el("th", { scope: "row", className: "app", textContent: app.name }),
      el("td", { className: "track" }, fill),
      el("td", { className: "value", textContent: app.seconds < 60 ? "< 1 perc" : duration(app.seconds) }));
  });
  return el("table", {}, el("tbody", {}, ...rows));
}

function historyTable(rows) {
  const used = new Map(rows.map((row) => [row.date, row.total_seconds]));
  const now = new Date();
  const days = Array.from({ length: 30 }, (_, back) => {
    const day = new Date(now.getFullYear(), now.getMonth(), now.getDate() - back);
    const key = [day.getFullYear(), day.getMonth() + 1, day.getDate()]
      .map((part) => String(part).padStart(2, "0")).join("-");
    return { day, seconds: used.get(key) };
  });
  const known = days.filter(({ seconds }) => seconds != null);
  if (!known.length) return el("p", { className: "muted", textContent: "Az utolsó 30 napból nincs adat." });

  const longest = Math.max(...known.map(({ seconds }) => seconds), 1);
  const heading = (text, className = "") => el("th", { scope: "col", textContent: text, className });
  const body = el("tbody");
  for (const { day, seconds } of days) {
    const bar = el("td", { className: "track" });
    if (seconds) {
      const fill = el("span");
      fill.style.width = `${(seconds / longest) * 100}%`;
      bar.append(fill);
    }
    body.append(el("tr", {},
      el("th", { scope: "row", textContent: dayName(day) }),
      bar,
      el("td", { className: "value", textContent: seconds == null ? "–" : duration(seconds) })));
  }
  return el("table", {},
    el("thead", {}, el("tr", {}, heading("Nap"), el("td"), heading("Használat", "value"))),
    body);
}

// --- Pairing -----------------------------------------------------------------

let pairing = null;
let pairingChild = null;

async function startPairing() {
  const dialog = $("#pair-dialog");
  stopPairing();
  const current = pairing = { timers: [] };
  showError(dialog, null);
  $("#pair-waiting").hidden = false;
  $("#pair-done").hidden = true;
  $("#pair-renew").hidden = true;
  $("#pair-code").textContent = "…";
  $("#pair-expiry").textContent = "";
  $("#pair-command").textContent = "…";
  $("#pair-app").textContent = `${location.host}/app`;
  try {
    const known = new Set((await api("GET", "/devices")).map((device) => device.id));
    const { code, expires_in_seconds } = await api("POST", "/devices/pairing-code", { child_id: pairingChild.id });
    if (pairing !== current) return;
    $("#pair-code").textContent = code;
    $("#pair-command").textContent = `curl -fsSL ${location.origin}/install.sh | sudo bash -s -- ${code}`;
    const expiresAt = Date.now() + expires_in_seconds * 1000;

    const tick = () => {
      const left = Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000));
      $("#pair-expiry").textContent = left
        ? `Még ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")} percig érvényes, egyszer használható.`
        : "Ez a kód lejárt.";
      if (!left) {
        stopPairing();
        $("#pair-renew").hidden = false;
      }
    };
    const check = async () => {
      try {
        const added = (await api("GET", "/devices")).find((device) => !known.has(device.id));
        if (pairing !== current || !added) return;
        stopPairing();
        $("#pair-waiting").hidden = true;
        $("#pair-done").textContent = `Csatlakozott: ${added.name}`;
        $("#pair-done").hidden = false;
        loadDevices();
      } catch { /* the next check tries again */ }
    };
    current.timers.push(setInterval(tick, 1000), setInterval(check, 5000));
    tick();
  } catch (error) {
    if (pairing !== current) return;
    $("#pair-waiting").hidden = true;
    $("#pair-renew").hidden = false;
    showError(dialog, error instanceof ApiError ? error.message : GENERIC_ERROR);
  }
}

function stopPairing() {
  pairing?.timers.forEach(clearInterval);
  pairing = null;
}

function openPairing(child) {
  pairingChild = child;
  openDialog("#pair-dialog", child.name);
  startPairing();
}
$("#pair-renew").addEventListener("click", startPairing);
$("#pair-dialog").addEventListener("close", stopPairing);

// --- Start -------------------------------------------------------------------

function refreshIfVisible() {
  if (!document.hidden && !$("#home").hidden) loadDevices();
}
setInterval(refreshIfVisible, REFRESH_MS);
document.addEventListener("visibilitychange", refreshIfVisible);

if (session.access) showHome();
else showAuth();
