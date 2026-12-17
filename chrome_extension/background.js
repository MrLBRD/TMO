importScripts("reuse.js");

// Mise à jour par TMO (23/11/2026) : l'installeur remplace les fichiers du dossier
// chrome_extension, mais Chrome garde l'ancienne version d'une extension non empaquetée
// tant qu'on ne la recharge pas. On relit le manifest sur le disque au démarrage du
// service worker et toutes les 10 min (et à chaque scan, voir onCreated) : version
// différente = rechargement automatique, sans geste dans chrome://extensions.
async function reloadIfUpdated() {
  try {
    const res = await fetch(chrome.runtime.getURL("manifest.json"), { cache: "no-store" });
    const onDisk = (await res.json()).version;
    if (onDisk && onDisk !== chrome.runtime.getManifest().version) {
      chrome.runtime.reload();
      return true;
    }
  } catch (e) {
    // Lecture impossible : on garde la version chargée.
  }
  return false;
}
reloadIfUpdated();
setInterval(reloadIfUpdated, 10 * 60 * 1000);

const TARGET_PATH = "/wp-admin/admin.php";
const TARGET_PARAM = "wc-better-management";
const STORAGE_KEY = "tmo_tracked_tabs";
const LAST_ORDER_KEY = "tmo_last_order_id";
const LAST_CLEANUP_KEY = "tmo_last_cleanup";
// Sites dont les onglets sont suivis (protocole + hôte, port libre pour le labo
// local). Garder en phase avec "matches" dans manifest.json.
const ALLOWED_SITES = new Set([
  "https://univers-crampons.fr",
  "https://www.univers-crampons.fr",
  "http://localhost",
]);

function isAllowedAdminUrl(u) {
  return ALLOWED_SITES.has(`${u.protocol}//${u.hostname}`) && u.pathname === TARGET_PATH;
}

// Sérialise les opérations qui lisent puis réécrivent chrome.storage.local
// (trackTab/untrackTab/cleanupTabs). Sans ça, deux scans rapprochés (nouvelle
// douchette rapide) déclenchent des onCreated/onUpdated quasi simultanés :
// chacun lit le même état avant que l'autre n'ait écrit, et la dernière
// écriture gagne — les entrées précédentes du tracking sont perdues.
let _storageQueue = Promise.resolve();
function serialized(fn) {
  const run = _storageQueue.then(fn, fn);
  _storageQueue = run.catch(() => {});
  return run;
}

// Vérifie si une URL est une ouverture TMO (avec orderCheck)
function isTmoOpenUrl(url) {
  try {
    const u = new URL(url);
    return isAllowedAdminUrl(u)
      && u.searchParams.get("page") === TARGET_PARAM
      && !!u.searchParams.get("orderCheck");
  } catch { return false; }
}

// Vérifie si une URL porte une marque d'ouverture TMO qui survit à
// l'impression : le plugin ne retire que orderCheck, pas tmoTab (ajouté par
// TMO à chaque ouverture) ni carrierCode (ajouté si le ticket le fournit —
// couvre les onglets ouverts par les versions de TMO antérieures à tmoTab).
function hasTmoMarker(url) {
  try {
    const u = new URL(url);
    return isAllowedAdminUrl(u)
      && u.searchParams.get("page") === TARGET_PARAM
      && (!!u.searchParams.get("orderCheck")
        || u.searchParams.get("tmoTab") === "1"
        || !!u.searchParams.get("carrierCode"));
  } catch { return false; }
}

// Vérifie si une URL est une page wc-better-management (avec ou sans orderCheck)
function isTargetPage(url) {
  try {
    const u = new URL(url);
    return isAllowedAdminUrl(u)
      && u.searchParams.get("page") === TARGET_PARAM;
  } catch { return false; }
}

// Extrait l'order_id (orderCheck) d'une URL, si présent
function extractOrderId(url) {
  try {
    return new URL(url).searchParams.get("orderCheck") || null;
  } catch { return null; }
}

// Ajouter un tab ID au tracking, associé à son order_id (tabId -> orderId)
async function trackTab(tabId, orderId) {
  const data = await chrome.storage.local.get(STORAGE_KEY);
  const tracked = data[STORAGE_KEY] || {};
  tracked[tabId] = orderId;
  const toSet = { [STORAGE_KEY]: tracked };
  if (orderId) toSet[LAST_ORDER_KEY] = orderId;
  await chrome.storage.local.set(toSet);
}

// Retirer un tab ID du tracking
async function untrackTab(tabId) {
  const data = await chrome.storage.local.get(STORAGE_KEY);
  const tracked = data[STORAGE_KEY] || {};
  if (!(tabId in tracked)) return;
  delete tracked[tabId];
  await chrome.storage.local.set({ [STORAGE_KEY]: tracked });
}

// Onglets TMO à gérer, triés du plus récent au plus ancien :
// - tout onglet dont l'URL porte une marque TMO (hasTmoMarker), même s'il n'a
//   jamais été tracké (event onCreated/onUpdated manqué, onglet restauré...) ;
// - les onglets trackés restés sur wc-better-management, même si l'URL a
//   perdu toute marque (ex. navigation entre les onglets internes du plugin).
// Tout onglet marqué est enregistré au passage dans le tracking : il reste
// ainsi reconnu plus tard, même une fois ses paramètres retirés de l'URL.
// Purge aussi du tracking les onglets qui n'existent plus.
// Note: la permission "tabs" (et non "activeTab") est requise pour lire l'URL
// de TOUS les onglets via chrome.tabs.query({}), pas seulement l'onglet actif.
async function getTmoTabs() {
  const data = await chrome.storage.local.get(STORAGE_KEY);
  const tracked = data[STORAGE_KEY] || {};
  const allTabs = await chrome.tabs.query({});
  let dirty = false;

  const existingIds = new Set(allTabs.map(t => String(t.id)));
  for (const id of Object.keys(tracked)) {
    if (!existingIds.has(id)) { delete tracked[id]; dirty = true; }
  }

  const tabs = [];
  for (const tab of allTabs) {
    if (tab.id === undefined || tab.pinned) continue;
    if (hasTmoMarker(tab.url)) {
      if (!(tab.id in tracked)) { tracked[tab.id] = extractOrderId(tab.url); dirty = true; }
      tabs.push(tab);
    } else if (tab.id in tracked && isTargetPage(tab.url)) {
      tabs.push(tab);
    }
  }
  if (dirty) await chrome.storage.local.set({ [STORAGE_KEY]: tracked });

  // Plus récent d'abord, par tab.id : Chrome l'incrémente à chaque création
  // d'onglet, et TMO ouvre toujours un nouvel onglet. Ni lastAccessed (dépend
  // du focus) ni la date de tracking (un scan rapide peut déclencher le
  // cleanup avant que les onglets suivants soient trackés) ne sont fiables.
  return tabs.sort((a, b) => b.id - a.id);
}

// Détermine l'onglet à cibler pour l'impression hors-focus :
// 1. l'onglet dont l'URL porte exactement le dernier order_id ouvert par TMO
// 2. à défaut, parmi les onglets trackés (ouverts par TMO), le plus récemment actif
// 3. à défaut, parmi tous les onglets wc-better-management, le plus récemment actif
async function findPrintTarget() {
  const data = await chrome.storage.local.get([STORAGE_KEY, LAST_ORDER_KEY]);
  const tracked = data[STORAGE_KEY] || {};
  const lastOrderId = data[LAST_ORDER_KEY];

  const allTabs = await chrome.tabs.query({});
  const candidates = allTabs.filter(tab => tab.id !== undefined && isTargetPage(tab.url));
  if (!candidates.length) return null;

  if (lastOrderId) {
    const exact = candidates.find(tab => extractOrderId(tab.url) === lastOrderId);
    if (exact) return exact;
  }

  const trackedIds = new Set(Object.keys(tracked).map(Number));
  const trackedCandidates = candidates.filter(tab => trackedIds.has(tab.id));
  const pool = trackedCandidates.length ? trackedCandidates : candidates;

  return pool.sort((a, b) => (b.lastAccessed || 0) - (a.lastAccessed || 0))[0];
}

// Cleanup : ferme tous les onglets TMO sauf le plus récent, toutes fenêtres
// confondues — Chrome ouvre l'URL dans la dernière fenêtre active, qui n'est
// pas forcément celle des onglets précédents ; un regroupement par fenêtre
// laissait un onglet par fenêtre s'accumuler. L'onglet conservé garde le
// navigateur ouvert ; une fenêtre qui ne contenait qu'un ancien onglet TMO se
// ferme avec lui.
async function cleanupTabs(reason) {
  const tabs = await getTmoTabs();
  const toClose = tabs.slice(1);
  const errors = [];

  // Un onglet à la fois : un échec (ex. "Tabs cannot be edited right now"
  // pendant un glisser d'onglet) ne doit pas empêcher de fermer les autres —
  // l'alarme périodique retentera.
  for (const tab of toClose) {
    try {
      await chrome.tabs.remove(tab.id);
      await untrackTab(tab.id);
    } catch (err) {
      errors.push(String((err && err.message) || err));
    }
  }

  // Dernier passage consultable dans la page Options (diagnostic en prod).
  const report = {
    at: Date.now(),
    reason: reason || "unknown",
    found: tabs.length,
    closed: toClose.length - errors.length,
    errors,
  };
  await chrome.storage.local.set({ [LAST_CLEANUP_KEY]: report });
  if (toClose.length || errors.length) console.info("[TMO] cleanup", report);
}

// Onglets tout juste créés dont l'URL n'était pas encore connue à onCreated :
// la réutilisation est retentée au premier onUpdated qui la donne. En mémoire
// seulement — si le service worker redémarre entre-temps, on retombe sur le
// comportement sans réutilisation.
const freshTabs = new Set();

// Ouverture TMO dans un nouvel onglet : on essaie d'abord de faire ouvrir la
// commande par l'onglet déjà en place (reuse.js). Le candidat est celui que
// cleanupTabs garderait (onglet TMO le plus récent) : la réutilisation ne
// prend donc jamais un onglet wc-better-management ouvert à la main, et le
// cleanup qui suit conserve bien l'onglet réutilisé.
async function handleTmoOpen(tab, url, reason) {
  const orderId = extractOrderId(url);
  const candidate = (await getTmoTabs()).find(t => t.id !== tab.id);
  const reused = await tryReuseTab(chrome, candidate, tab, url);
  // Réutilisé : c'est l'onglet existant qui porte désormais la commande
  // (cible du raccourci d'impression global via le tracking).
  await trackTab(reused ? candidate.id : tab.id, orderId);
  await cleanupTabs(reused ? "reused" : reason);
}

// Tracker quand une tab TMO est créée. pendingUrl : pour un onglet ouvert par
// `chrome.exe <url>`, tab.url est encore vide à ce stade.
chrome.tabs.onCreated.addListener((tab) => {
  const url = tab.pendingUrl || tab.url;
  if (url && isTmoOpenUrl(url)) {
    // Extension mise à jour par TMO depuis son chargement : on recharge, et cet onglet se
    // charge normalement (pas de réutilisation pour ce scan).
    serialized(async () => (await reloadIfUpdated()) ? undefined : handleTmoOpen(tab, url, "created"));
  } else if (tab.id !== undefined) {
    freshTabs.add(tab.id);
  }
});

// Tracker quand une tab est mise à jour avec orderCheck
chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  // Un onglet reste « neuf » tant qu'il n'a pas reçu de vraie adresse
  // (about:blank et page Nouvel onglet ne comptent pas).
  const fresh = !!changeInfo.url && changeInfo.url.startsWith("http") && freshTabs.delete(tabId);
  if (changeInfo.url && isTmoOpenUrl(changeInfo.url)) {
    serialized(async () => {
      if (fresh) return handleTmoOpen(tab, changeInfo.url, "updated");
      await trackTab(tabId, extractOrderId(changeInfo.url));
      await cleanupTabs("updated");
    });
  } else if (changeInfo.status === "complete" && hasTmoMarker(tab.url)) {
    // Filet de sécurité : fin de chargement d'une page TMO (avant toute
    // impression). Si l'ouverture n'a pas été trackée, on la rattrape ici ;
    // cleanupTabs enregistre les onglets marqués et ferme les anciens.
    serialized(() => cleanupTabs("loaded"));
  }
});

// Nettoyer le tracking quand une tab est fermée
chrome.tabs.onRemoved.addListener((tabId) => {
  freshTabs.delete(tabId);
  serialized(() => untrackTab(tabId));
});

// Commandes et autres triggers
chrome.commands.onCommand.addListener((cmd) => {
  if (cmd === "cleanup-tabs") serialized(() => cleanupTabs("shortcut"));
});
chrome.action.onClicked.addListener(() => serialized(() => cleanupTabs("action")));

// Raccourci global d'impression (actif même si l'onglet Woo n'a pas le focus).
// Le canal "onglet actif" (raccourci configurable) est géré directement par
// content_script.js — celui-ci ne sert que de relai pour le cas hors-focus,
// seul cas où chrome.commands (touche fixe, remappable via
// chrome://extensions/shortcuts) est nécessaire.
chrome.commands.onCommand.addListener(async (cmd) => {
  if (cmd !== "trigger-print-global") return;

  const target = await findPrintTarget();
  if (!target || target.id === undefined) {
    console.warn("[TMO] Aucun onglet commande ouvert pour l'impression.");
    return;
  }

  // Ramène l'onglet et sa fenêtre au premier plan avant d'imprimer — sans ça,
  // l'impression partirait sur un onglet resté en arrière-plan.
  try {
    await chrome.tabs.update(target.id, { active: true });
    if (target.windowId !== undefined) {
      await chrome.windows.update(target.windowId, { focused: true });
    }
  } catch (err) {
    console.warn("[TMO] Échec mise au premier plan de l'onglet :", err);
  }

  try {
    await chrome.tabs.sendMessage(target.id, {
      action: "tmo-print-request",
      source: "global_shortcut",
    });
  } catch (err) {
    console.warn("[TMO] Échec envoi message impression :", err);
  }
});

// Touche « Compté » du mini-clavier : relayée à la fenêtre de vérification sans lui donner
// le focus, la douchette doit rester sur TMO pendant la préparation.
chrome.commands.onCommand.addListener(async (cmd) => {
  if (cmd !== "trigger-count-global") return;
  const target = await findPrintTarget();
  if (!target || target.id === undefined) return;
  try {
    await chrome.tabs.sendMessage(target.id, { action: "tmo-count-request" });
  } catch (err) {
    console.warn("[TMO] Échec envoi « Compté » :", err);
  }
});

// Au démarrage de Chrome, les tab IDs repartent de zéro : le tracking de la
// session précédente ne correspond plus à rien (voire à d'autres onglets).
chrome.runtime.onStartup.addListener(() => serialized(async () => {
  await chrome.storage.local.remove(STORAGE_KEY);
  await cleanupTabs("startup");
}));
chrome.runtime.onInstalled.addListener(() => serialized(() => cleanupTabs("installed")));

// Filet de sécurité périodique (chrome.alarms : plus fiable que setInterval
// pour un service worker, qui peut être suspendu).
chrome.alarms.create("cleanup-tabs", { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "cleanup-tabs") serialized(() => cleanupTabs("alarm"));
});
