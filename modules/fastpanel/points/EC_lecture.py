# ══════════════════════════════════════════════════════════════════════════════
# TITRE      : Fastpanel : la lecture du panneau (référence)
# LICENCE    : AGPL-3.0
# AUTEUR     : Atek Drisse
# GIT        : github.com/Marplestrange
# MAIL       : marplestrange@cassandra.center
# MODULE     : fastpanel
# ZONE       : EC
# RUNTIME    : python
# VERSION CN : néant
# VERSION EC : EC0 (référence 0.4.0)  #4db299
# HÔTE CN    : CN_module.py · lecture @1.0
# RÔLE       : s'adapte à la version de FastPanel : choisit les requêtes selon les colonnes que le schéma porte, puis met en forme ce qui a été lu, sans jamais toucher la base.
# MÉTHODE    : fonctions pures : le plan lit un schéma (tables et colonnes) et rend des requêtes SELECT ; la forme lit des lignes et rend des dictionnaires ; le nexus exécute les requêtes (lecture seule), jamais l'EC.
# ══════════════════════════════════════════════════════════════════════════════
# ▼▼▼ BORNE EC point=lecture contrat=@1.0 version=EC0 empreinte=4db299 ▼▼▼
from datetime import datetime, timedelta
import json
import re

RE_HOTE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})$")

ETATS_ACTIFS = {"active", "running", "started", "on", "up", "1", "true", "enabled"}

def _t(v):
    return "" if v is None else str(v)

def _mo(v):
    try:
        return round(float(v or 0) / 1048576.0, 2)
    except (TypeError, ValueError):
        return 0.0

def _vrai(v):
    return str(v).strip().lower() in ("1", "true", "t", "yes", "active", "enabled")

def nom_hote(d):
    d = (d or "").strip().lower()
    for p in ("http://", "https://"):
        if d.startswith(p):
            d = d[len(p):]
    d = d.split("/")[0]
    return d[4:] if d.startswith("www.") else d

def hote_valide(d):
    """Un nom d'hôte, rien d'autre : ni le « _ » de la page par défaut de nginx, ni un joker (deux sites fantômes ont reçu des alertes en V18)."""
    return bool(RE_HOTE.match(str(d or "").strip().rstrip(".").lower()))

def php_normalise(v):
    """« 83 » -> « 8.3 » : FastPanel range la version PHP d'un backend sous la forme compacte."""
    s = str(v or "").strip()
    if not s or not any(c.isdigit() for c in s):
        return ""
    return s[0] + "." + s[1:] if s.isdigit() and len(s) >= 2 else s

def _jours(date_iso, maintenant):
    """Jours entre l'instant reçu et une date ISO (les dix premiers caractères comptent). None si la date n'en est pas une."""
    if not re.match(r"^\d{4}-\d{2}-\d{2}", str(date_iso or "")):
        return None
    fin = datetime.strptime(str(date_iso)[:10], "%Y-%m-%d")
    base = maintenant.replace(hour=0, minute=0, second=0, microsecond=0)
    return (fin - base).days

def _actif(etat):
    e = str(etat or "").strip().lower()
    return e in ETATS_ACTIFS or e.startswith("activ")

def _liste(d):
    """Une réponse de liste : directe, ou enveloppée dans « data »."""
    if isinstance(d, dict) and isinstance(d.get("data"), list):
        d = d["data"]
    elif isinstance(d, dict):
        d = [d] if d else []
    return [x for x in (d or []) if isinstance(x, dict)]

def _cols(schema, table):
    return set((schema or {}).get(table) or [])

def _premiere(cols, *candidats):
    return next((c for c in candidats if c in cols), "")

def plan_utilisateurs(schema, options):
    cols = _cols(schema, "panel_account")

    def c(nom, defaut="''"):
        return "COALESCE(p.%s,%s)" % (nom, defaut) if nom in cols else defaut
    return {"requetes": [
        "SELECT p.username, %s, %s, %s, %s, %s, %s, %s, (SELECT COUNT(*) FROM site s WHERE s.owner_id = p.id), (SELECT COUNT(*) FROM db d WHERE d.owner_id = p.id) "
        "FROM panel_account p ORDER BY p.username" % (c("home_dir"), c("status"), c("roles"), c("ssh_access", "0"), c("quota_value", "0"), c("restore_email"), c("created_at"))]}

def plan_sites(schema, options):
    cert = _cols(schema, "certificate")
    fin = "c.expired_at" if "expired_at" in cert else ("c.expires" if "expires" in cert else "''")
    principale = ("SELECT s.domain, COALESCE(p.username,''), COALESCE(s.status,''), s.certificate_id, %s FROM site s "
                  "LEFT JOIN panel_account p ON s.owner_id = p.id LEFT JOIN certificate c ON s.certificate_id = c.id ORDER BY s.domain" % fin)
    wb = _cols(schema, "website_backends")
    php = None
    if {"frontend_id", "handler", "handler_version"} <= wb:
        ordre = "ORDER BY COALESCE(b.main,0) DESC, b.id" if "main" in wb else "ORDER BY b.id"
        php = "SELECT s.domain, COALESCE(b.handler,''), COALESCE(b.handler_version,'') FROM website_backends b JOIN site s ON b.frontend_id = s.id " + ordre
    stats = None
    if "site_id" in _cols(schema, "site_stats"):
        stats = "SELECT s.domain, COALESCE(t.error_count,0), COALESCE(t.status_code,0), COALESCE(t.size,0), COALESCE(t.databases_size,0) FROM site_stats t JOIN site s ON t.site_id = s.id"
    return {"requetes": [principale, php, stats]}

def plan_bases(schema, options):
    cols = _cols(schema, "db")
    site = "s.domain" if "site_id" in cols else "''"
    jointure = "LEFT JOIN site s ON d.site_id = s.id" if "site_id" in cols else ""

    def c(nom, defaut):
        return "COALESCE(d.%s,%s)" % (nom, defaut) if nom in cols else defaut
    utilisateurs = ("(SELECT GROUP_CONCAT(du.login, ', ') FROM datbases_users lu JOIN database_user du ON du.id = lu.user_id WHERE lu.database_id = d.id)"
                    if _cols(schema, "datbases_users") and _cols(schema, "database_user") else "''")
    return {"requetes": ["SELECT d.name, %s, %s, COALESCE(p.username,''), COALESCE(%s,''), %s, %s, %s, %s, d.id FROM db d LEFT JOIN panel_account p ON d.owner_id = p.id %s ORDER BY d.name"
                         % (c("engine", "'mysql'"), c("size", "0"), site, c("charset", "''"), c("created_at", "''"), c("dump_at", "''"), utilisateurs, jointure)]}

def plan_ftp(schema, options):
    cols = _cols(schema, "ftp_account")
    site = "COALESCE(s.domain,'')" if "virtualhost_id" in cols else "''"
    jointure = "LEFT JOIN site s ON f.virtualhost_id = s.id" if "virtualhost_id" in cols else ""
    dossier = "COALESCE(f.home_dir,'')" if "home_dir" in cols else "''"
    actif = "f.enabled" if "enabled" in cols else "1"
    cree = "COALESCE(f.created,'')" if "created" in cols else "''"
    return {"requetes": ["SELECT f.name, %s, %s, COALESCE(p.username,''), %s, %s FROM ftp_account f LEFT JOIN panel_account p ON f.owner_id = p.id %s ORDER BY f.name" % (dossier, actif, site, cree, jointure)]}

def plan_mail(schema, options):
    cols = _cols(schema, "mailboxes")
    adr = _premiere(cols, "address", "email", "login")
    if not cols or not adr:
        return {"erreur": "la table des boîtes mail est absente ou d'un schéma inconnu (autre version de FastPanel ?)"}
    q, t, a = _premiere(cols, "quota"), _premiere(cols, "size", "used"), _premiere(cols, "enabled", "active")
    dom = "domain_id" in cols and bool(_cols(schema, "email_domain"))
    return {"requetes": ["SELECT m.%s, %s, %s, %s, %s FROM mailboxes m %s ORDER BY m.%s"
                         % (adr, "COALESCE(m.%s,0)" % q if q else "0", "COALESCE(m.%s,0)" % t if t else "0", "COALESCE(m.%s,1)" % a if a else "1",
                            "COALESCE(e.name,'')" if dom else "''", "LEFT JOIN email_domain e ON m.domain_id = e.id" if dom else "", adr)]}

def plan_dns(schema, options):
    cols = _cols(schema, "record")
    nom, typ, val = _premiere(cols, "name", "host"), _premiere(cols, "type", "rtype"), _premiere(cols, "value", "content", "data")
    if not cols or not (nom and typ and val):
        return {"erreur": "la table des enregistrements DNS est absente ou d'un schéma inconnu (autre version de FastPanel ?)"}
    ttl = _premiere(cols, "ttl")
    zone = "domain_id" in cols and bool(_cols(schema, "domain"))
    return {"requetes": ["SELECT %s, r.%s, r.%s, r.%s, %s FROM record r %s ORDER BY 1, r.%s"
                         % ("COALESCE(d.name,'')" if zone else "''", nom, typ, val, "COALESCE(r.%s,0)" % ttl if ttl else "0", "LEFT JOIN domain d ON r.domain_id = d.id" if zone else "", typ)]}

def forme_utilisateurs(jeux, options):
    sortie = []
    for r in jeux[0]:
        if not r[0]:
            continue
        quota = round(float(r[5] or 0) / 1073741824.0, 2)
        sortie.append({"compte": r[0], "dossier": _t(r[1]), "statut": _t(r[2]) or "active", "roles": _t(r[3]), "ssh": _vrai(r[4]),
                       "quota_go": quota if quota > 0 else None, "courriel": _t(r[6]), "cree": _t(r[7])[:19], "sites": r[8], "bases": r[9]})
    return sortie

def forme_sites(jeux, options):
    maintenant = datetime.strptime(options["maintenant"][:19], "%Y-%m-%d %H:%M:%S")
    seuil = options.get("seuil", 30)
    php = {}
    for r in jeux[1]:
        d = nom_hote(r[0])
        if d and d not in php:
            php[d] = {"gestionnaire": _t(r[1]), "php": php_normalise(r[2])}
    stats = {}
    for r in jeux[2]:
        if r[0]:
            stats[nom_hote(r[0])] = {"erreurs": r[1], "code_http": r[2], "fichiers_mo": _mo(r[3]), "bases_mo": _mo(r[4])}
    sortie = []
    for r in jeux[0]:
        if not hote_valide(r[0]):
            continue
        attache = r[3] is not None and str(r[3]) not in ("", "0")
        j = _jours(r[4], maintenant) if attache else None
        etat = "aucun" if not attache else ("inconnu" if j is None else ("echu" if j <= 0 else ("proche" if j <= seuil else "actif")))
        s = {"domaine": r[0], "proprietaire": r[1], "statut": _t(r[2]), "ssl": {"etat": etat, "jours": j, "echeance": _t(r[4])[:10] if j is not None else ""}}
        s.update(php.get(nom_hote(r[0]), {"gestionnaire": "", "php": ""}))
        s.update(stats.get(nom_hote(r[0]), {}))
        sortie.append(s)
    return sortie

def forme_bases(jeux, options):
    return [{"id": r[9], "nom": r[0], "moteur": r[1] or "mysql", "taille_mo": _mo(r[2]), "proprietaire": r[3], "site": r[4], "jeu": r[5],
             "cree": _t(r[6])[:19], "derniere_copie": _t(r[7])[:19], "utilisateurs": _t(r[8])} for r in jeux[0] if r[0]]

def forme_ftp(jeux, options):
    return [{"compte": r[0], "dossier": r[1], "statut": "active" if _vrai(r[2]) else "suspendu", "proprietaire": r[3], "site": r[4], "cree": _t(r[5])[:19]} for r in jeux[0] if r[0]]

def forme_mail(jeux, options):
    sortie = []
    for r in jeux[0]:
        if r[0]:
            sortie.append({"adresse": r[0], "domaine": r[4] or (str(r[0]).split("@")[-1] if "@" in str(r[0]) else ""), "quota_mo": round(float(r[1] or 0) / 1048576.0, 1),
                           "utilise_mo": round(float(r[2] or 0) / 1048576.0, 1), "statut": "active" if _vrai(r[3]) else "suspendue"})
    return sortie

def forme_dns(jeux, options):
    return [{"zone": r[0], "nom": r[1], "type": r[2], "valeur": r[3], "ttl": r[4]} for r in jeux[0] if r[1] or r[3]]

def forme_services(jeux, options):
    """Un service par identifiant : le panneau décrit exim sous deux clés (name et service), les compter deux fois comptait un service de trop."""
    vus, sortie = set(), []
    for s in _liste(jeux[0]):
        ident = s.get("id")
        if ident is None or str(ident) in vus:
            continue
        noms = []
        for cle in ("name", "service", "unit", "title"):
            n = str(s.get(cle) or "").strip()
            if n and n.lower().replace(".service", "") not in [x.lower().replace(".service", "") for x in noms]:
                noms.append(n)
        if not noms:
            continue
        vus.add(str(ident))
        etat = str(s.get("state") or s.get("status") or "")
        sortie.append({"id": str(ident), "nom": noms[0], "alias": [x.lower().replace(".service", "") for x in noms[1:]], "etat": etat, "actif": _actif(etat)})
    return sortie

SECRET_CLE = re.compile(r"((?:pass(?:word|wd)?|pwd|token|secret|api[_-]?key|apikey|auth)\s*[=:]\s*)(\S+)", re.I)
SECRET_P = re.compile(r"(\s-p)(\S+)")
SECRET_URL = re.compile(r"(://[^/\s:@]+:)([^@\s]+)(@)")
LIVRES = {"delivered", "sent", "ok", "success", "accepted"}

def _c(cols, alias, nom, defaut="''"):
    """COALESCE(alias.nom, défaut) quand la colonne existe dans CETTE version du panneau, sinon la valeur neutre."""
    return 'COALESCE(%s"%s",%s)' % (alias + "." if alias else "", nom, defaut) if nom in cols else defaut

def _absente(table):
    return {"erreur": "la table « %s » est absente de la base du panneau (autre version de FastPanel ?)" % table}

def _n(v):
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0

def _noms_env(texte):
    """Les NOMS des variables d'environnement d'un backend, jamais leurs valeurs (un mot de passe s'y range souvent)."""
    t = _t(texte).strip()
    if not t:
        return []
    try:
        d = json.loads(t)
        if isinstance(d, dict):
            return sorted(str(k) for k in d)
        if isinstance(d, list):
            return sorted({str(x.get("name") or x.get("key") or x.get("Name") or "") if isinstance(x, dict) else str(x).split("=")[0] for x in d} - {""})
    except ValueError:
        pass
    return sorted({l.split("=")[0].strip() for l in re.split(r"[\r\n;]+", t) if "=" in l and l.split("=")[0].strip()})

def _masquer(commande, longueur=200):
    """Une commande planifiée sans les mots de passe qu'on y écrit (--password=…, token=…, -pMotDePasse, https://user:mdp@hôte)."""
    t = SECRET_URL.sub(r"\1***\3", _t(commande))
    t = SECRET_CLE.sub(r"\1***", t)
    t = SECRET_P.sub(r"\1***", t)
    return t[:longueur]

def _famille(type_, handler, app, processus, commande):
    tout = " ".join(_t(x).lower() for x in (handler, app, commande))
    if "node" in tout or "pm2" in _t(processus).lower() or "npm" in tout or "yarn" in tout:
        return "node"
    if "proxy" in _t(type_).lower():
        return "proxy"
    if "php" in _t(type_).lower() or "php" in tout or "fpm" in tout or "itk" in tout or "fcgi" in tout:
        return "php"
    return "autre"

def _fenetre(options):
    j = _n(options.get("jours")) or 7
    return max(1, min(90, j))

def _depart(options):
    """Le début de la fenêtre, en texte : l'instant reçu moins la durée. Rien ne se lit à l'horloge."""
    try:
        fin = datetime.strptime(_t(options.get("maintenant"))[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""
    return (fin - timedelta(days=_fenetre(options))).strftime("%Y-%m-%d %H:%M:%S")

def plan_backends(schema, options):
    wb = _cols(schema, "website_backends")
    if not wb:
        return _absente("website_backends")
    jointure = "LEFT JOIN site s ON b.frontend_id = s.id" if "frontend_id" in wb and _cols(schema, "site") else ""
    site = "COALESCE(s.domain,'')" if jointure else "''"
    ident = "b.id" if "id" in wb else "0"
    champs = ", ".join([site] + [_c(wb, "b", n) for n in ("location", "type", "handler", "handler_version", "app_type", "process_type", "app_file", "exec_start", "work_dir", "addr")]
                       + [_c(wb, "b", "port", "0"), _c(wb, "b", "proto"), _c(wb, "b", "service_name"), _c(wb, "b", "main", "0"), _c(wb, "b", "environment"), ident])
    cibles = None
    ut = _cols(schema, "site_upstream_target")
    if {"backend_id", "address"} <= ut:
        cibles = "SELECT backend_id, %s, address FROM site_upstream_target ORDER BY backend_id, id" % _c(ut, "site_upstream_target", "type")
    return {"requetes": ["SELECT %s FROM website_backends b %s ORDER BY 1, b.id" % (champs, jointure), cibles]}

def forme_backends(jeux, options):
    cibles = {}
    for r in (jeux[1] if len(jeux) > 1 else []) or []:
        cibles.setdefault(r[0], []).append({"type": _t(r[1]), "adresse": _t(r[2])})
    sortie = []
    for r in jeux[0]:
        hote = _t(r[10])
        adresse = "%s:%s" % (hote, r[11]) if hote and _n(r[11]) else hote
        famille = _famille(r[2], r[3], r[5], r[6], r[8])
        sortie.append({"id": r[16], "site": _t(r[0]), "emplacement": _t(r[1]), "type": _t(r[2]), "famille": famille, "gestionnaire": _t(r[3]),
                       "version": php_normalise(r[4]) if famille == "php" else _t(r[4]), "application": _t(r[5]), "processus": _t(r[6]), "fichier": _t(r[7]),
                       "commande": _masquer(r[8]), "dossier": _t(r[9]), "adresse": adresse, "protocole": _t(r[12]), "service": _t(r[13]), "principal": _vrai(r[14]),
                       "variables": _noms_env(r[15]), "cibles": cibles.get(r[16], [])})
    return sortie

def plan_jetons_api(schema, options):
    a = _cols(schema, "api_tokens")
    if not a:
        return _absente("api_tokens")
    jointure = "LEFT JOIN panel_account p ON a.user_id = p.id" if "user_id" in a and _cols(schema, "panel_account") else ""
    compte = "COALESCE(p.username,'')" if jointure else "''"
    return {"requetes": ["SELECT %s, %s, %s, %s, %s, %s FROM api_tokens a %s ORDER BY a.id"
                         % (_c(a, "a", "id", "0"), _c(a, "a", "name"), compte, _c(a, "a", "scopes"), _c(a, "a", "constraint"), _c(a, "a", "expire_at"), jointure)]}

def forme_jetons_api(jeux, options):
    try:
        maintenant = datetime.strptime(_t(options.get("maintenant"))[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        maintenant = None
    sortie = []
    for r in jeux[0]:
        jours = _jours(r[5], maintenant) if maintenant else None
        etat = "sans_echeance" if jours is None and not _t(r[5]).strip() else ("inconnu" if jours is None else ("expire" if jours < 0 else "valide"))
        sortie.append({"id": r[0], "nom": _t(r[1]), "compte": _t(r[2]), "portee": _t(r[3]), "restriction": _t(r[4]), "expire": _t(r[5])[:19], "etat": etat, "jours": jours})
    return sortie

def plan_notifications_panneau(schema, options):
    k = _cols(schema, "channels")
    if not k:
        return _absente("channels")
    t = _cols(schema, "channel_triggers")
    champs = ", ".join([_c(k, "k", "id", "0"), _c(k, "k", "name"), _c(k, "k", "enabled", "0"), _c(k, "k", "type"), _c(k, "k", "bot_name"),
                        _c(k, "k", "notify_problem_interval"), _c(k, "k", "problem_period_minutes", "0"), _c(k, "k", "notify_on_recovery", "0"),
                        "CASE WHEN COALESCE(k.\"webhook_url\",'') <> '' THEN 1 ELSE 0 END" if "webhook_url" in k else "0",
                        "CASE WHEN COALESCE(k.\"token\",'') <> '' THEN 1 ELSE 0 END" if "token" in k else "0",
                        "CASE WHEN COALESCE(k.\"chat_id\",'') <> '' THEN 1 ELSE 0 END" if "chat_id" in k else "0"])
    declencheurs = None
    if t:
        declencheurs = "SELECT %s FROM channel_triggers d ORDER BY d.id" % ", ".join([_c(t, "d", n, v) for n, v in (("id", "0"), ("type", "''"), ("target", "''"), ("notification_enabled", "0"),
                                                                                                                   ("threshold", "0"), ("channel_id", "0"), ("problem_active", "0"), ("last_notification_sent_at", "''"))])
    return {"requetes": ["SELECT %s FROM channels k ORDER BY k.id" % champs, declencheurs]}

def forme_notifications_panneau(jeux, options):
    """Les canaux SANS leur jeton ni leur adresse de webhook : on dit seulement s'ils sont renseignés."""
    canaux = [{"id": r[0], "nom": _t(r[1]), "actif": _vrai(r[2]), "type": _t(r[3]), "robot": _t(r[4]), "intervalle": _t(r[5]), "periode_min": _n(r[6]), "au_retour": _vrai(r[7]),
               "configure": {"webhook": bool(_n(r[8])), "jeton": bool(_n(r[9])), "conversation": bool(_n(r[10]))}} for r in jeux[0]]
    declencheurs = [{"id": r[0], "type": _t(r[1]), "cible": _t(r[2]), "actif": _vrai(r[3]), "seuil": _n(r[4]), "canal": r[5], "en_probleme": _vrai(r[6]), "dernier_envoi": _t(r[7])[:19]}
                    for r in (jeux[1] if len(jeux) > 1 else []) or []]
    return {"canaux": canaux, "declencheurs": declencheurs}

def plan_courrier_sortant(schema, options):
    m, r = _cols(schema, "outbound_message"), _cols(schema, "outbound_rcpt_final")
    if not m:
        return _absente("outbound_message")
    if not r:
        return _absente("outbound_rcpt_final")
    manque = [n for n in ("ts", "from_domain") if n not in m] + [n for n in ("final_status", "final_ts") if n not in r]
    if manque:
        return {"erreur": "les tables du courrier sortant n'ont pas la colonne %s (autre version de FastPanel ?)" % ", ".join(manque)}
    depart = _depart(options)
    if not depart:
        return {"erreur": "l'instant (« maintenant ») manque : la fenêtre du courrier sortant se calcule sur lui, pas sur l'horloge"}
    octets = "COALESCE(SUM(bytes),0)" if "bytes" in m else "0"
    spam = ("COALESCE(AVG(spam_score),0), COALESCE(MAX(spam_score),0)" if "spam_score" in m else "0, 0")
    erreurs = ("SELECT %s, %s, COUNT(*) FROM outbound_rcpt_final WHERE final_ts >= '%s' AND LOWER(COALESCE(final_status,'')) NOT IN (%s) GROUP BY 1, 2 ORDER BY 3 DESC, 1 LIMIT 10"
               % (_c(r, "", "rcpt_domain"), _c(r, "", "smtp_code"), depart,
                  ", ".join("'%s'" % x for x in sorted(LIVRES))))
    return {"requetes": [
        "SELECT COUNT(*), %s, COUNT(DISTINCT from_domain), %s FROM outbound_message WHERE ts >= '%s'" % (octets, spam, depart),
        "SELECT COALESCE(final_status,''), COUNT(*) FROM outbound_rcpt_final WHERE final_ts >= '%s' GROUP BY 1 ORDER BY 2 DESC, 1" % depart,
        "SELECT COALESCE(from_domain,''), COUNT(*), %s FROM outbound_message WHERE ts >= '%s' GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 10" % (octets, depart),
        erreurs]}

def forme_courrier_sortant(jeux, options):
    g = (jeux[0] or [[0, 0, 0, 0, 0]])[0]
    statuts = {_t(r[0]): _n(r[1]) for r in jeux[1] or []}
    livres = sum(n for s, n in statuts.items() if s.lower() in LIVRES)
    return {"jours": _fenetre(options), "depuis": _depart(options), "messages": _n(g[0]), "mo": _mo(g[1]), "domaines": _n(g[2]), "spam_moyen": round(float(g[3] or 0), 2), "spam_max": round(float(g[4] or 0), 2),
            "statuts": statuts, "livres": livres, "echecs": sum(statuts.values()) - livres,
            "expediteurs": [{"domaine": _t(r[0]), "messages": _n(r[1]), "mo": _mo(r[2])} for r in jeux[2] or []],
            "erreurs": [{"domaine": _t(r[0]), "code": _t(r[1]), "nombre": _n(r[2])} for r in (jeux[3] if len(jeux) > 3 else []) or []]}

LIMITES = ("users", "sites", "databases", "dns_domains", "email_domains", "ftp_accounts", "sftp_accounts")

def plan_limites(schema, options):
    l = _cols(schema, "limits")
    if not l:
        return _absente("limits")
    t = _cols(schema, "limits_template")
    comptes = "SELECT %s, %s, %s FROM limits l %s %s ORDER BY 1" % (
        "COALESCE(p.username,'')" if "owner_id" in l and _cols(schema, "panel_account") else "''", ", ".join(_c(l, "l", n, "0") for n in LIMITES),
        "COALESCE(t.name,'')" if "template_id" in l and t else "''",
        "LEFT JOIN panel_account p ON l.owner_id = p.id" if "owner_id" in l and _cols(schema, "panel_account") else "",
        "LEFT JOIN limits_template t ON l.template_id = t.id" if "template_id" in l and t else "")
    modeles = "SELECT %s, %s, %s, %s FROM limits_template m ORDER BY m.id" % (_c(t, "m", "name"), ", ".join(_c(t, "m", n, "0") for n in LIMITES), _c(t, "m", "type"), _c(t, "m", "is_default", "0")) if t else None
    s = _cols(schema, "site_settings")
    debit = ("SELECT s.domain, %s, %s, %s, %s FROM site_settings x JOIN site s ON x.site_id = s.id ORDER BY s.domain"
             % (_c(s, "x", "req_limit", "0"), _c(s, "x", "req_limit_rate"), _c(s, "x", "req_limit_value", "0"), _c(s, "x", "burst", "0"))) if "site_id" in s and _cols(schema, "site") else None
    return {"requetes": [comptes, modeles, debit]}

def forme_limites(jeux, options):
    def quotas(r, d):
        return {n: _n(r[d + i]) for i, n in enumerate(LIMITES)}
    return {"comptes": [dict(compte=_t(r[0]), modele=_t(r[8]), **quotas(r, 1)) for r in jeux[0]],
            "modeles": [dict(nom=_t(r[0]), type=_t(r[8]), par_defaut=_vrai(r[9]), **quotas(r, 1)) for r in (jeux[1] if len(jeux) > 1 else []) or []],
            "debit_sites": [{"site": _t(r[0]), "actif": _vrai(r[1]), "debit": _t(r[2]), "valeur": _n(r[3]), "rafale": _n(r[4])} for r in (jeux[2] if len(jeux) > 2 else []) or []]}

DROITS = (("bases", ("grant_databases",)), ("fichiers", ("grant_files",)), ("taches", ("grant_jobs", "grarnt_jobs")), ("ftp", ("grant_ftp",)), ("sftp", ("grant_sftp,default:false", "grant_sftp")))

def plan_comptes_avances(schema, options):
    u = _cols(schema, "advanced_user")
    if not u:
        return _absente("advanced_user")
    p = _cols(schema, "advanced_user_permissions")
    # JAMAIS le mot de passe, son hachage, son sel ni le jeton de récupération : seulement qui il est et ce qu'il peut faire
    comptes = "SELECT %s FROM advanced_user u ORDER BY u.id" % ", ".join([_c(u, "u", "id", "0"), _c(u, "u", "email"), _c(u, "u", "roles"), _c(u, "u", "created_at")])
    colonnes = [(nom, _premiere(p, *cands)) for nom, cands in DROITS]
    site_col = _premiere(p, "virtualHost_id", "virtualhost_id", "site_id")
    droits = None
    if p and "user_id" in p:
        droits = "SELECT d.user_id, %s, %s FROM advanced_user_permissions d %s ORDER BY d.user_id, 3" % (
            ", ".join("COALESCE(d.\"%s\",0)" % c if c else "0" for _, c in colonnes), "COALESCE(s.domain,'')" if site_col and _cols(schema, "site") else "''",
            "LEFT JOIN site s ON d.\"%s\" = s.id" % site_col if site_col and _cols(schema, "site") else "")
    return {"requetes": [comptes, droits]}

def forme_comptes_avances(jeux, options):
    acces = {}
    for r in (jeux[1] if len(jeux) > 1 else []) or []:
        accordes = [nom for (nom, _), v in zip(DROITS, r[1:6]) if _vrai(v)]
        acces.setdefault(r[0], []).append({"site": _t(r[6]), "droits": accordes})
    return [{"id": r[0], "courriel": _t(r[1]), "roles": _t(r[2]), "cree": _t(r[3])[:19], "acces": acces.get(r[0], [])} for r in jeux[0]]

def plan_alias_mail(schema, options):
    a, r, m = _cols(schema, "aliases"), _cols(schema, "redirect"), _cols(schema, "mailboxes")
    if not a and not r:
        return _absente("aliases")
    adr = _premiere(m, "address", "email", "login")
    boite = ("COALESCE(m.\"%s\",'')" % adr) if adr else "''"
    jointure = "LEFT JOIN mailboxes m ON %s.box_id = m.id"
    alias = ("SELECT %s, %s, %s FROM aliases a %s ORDER BY 1, 2" % (boite, _c(a, "a", "address"), _c(a, "a", "login"), jointure % "a" if adr and "box_id" in a else "")) if a else None
    redirs = ("SELECT %s, %s FROM redirect r %s ORDER BY 1, 2" % (boite, _c(r, "r", "redirect_to"), jointure % "r" if adr and "box_id" in r else "")) if r else None
    return {"requetes": [alias, redirs]}

def forme_alias_mail(jeux, options):
    return {"alias": [{"boite": _t(r[0]), "alias": _t(r[1]), "identifiant": _t(r[2])} for r in jeux[0] or [] if r[1]],
            "redirections": [{"boite": _t(r[0]), "vers": _t(r[1])} for r in (jeux[1] if len(jeux) > 1 else []) or [] if r[1]]}

def plan_taches(schema, options):
    t = _cols(schema, "task")
    if not t:
        return _absente("task")
    com = _premiere(t, "commentss", "comments", "comment")
    p, s = _cols(schema, "panel_account"), _cols(schema, "site")
    champs = [_c(t, "t", "id", "0")] + [_c(t, "t", n) for n in ("minute", "hour", "day_of_month", "month", "day_of_week", "command")] + [_c(t, "t", "enabled", "0"),
              ('COALESCE(t."%s",\'\')' % com) if com else "''", _c(t, "t", "createdAt"),
              "COALESCE(p.username,'')" if p and "owner_id" in t else "''", "COALESCE(s.domain,'')" if s and "vhost_id" in t else "''"]
    jointures = ("LEFT JOIN panel_account p ON t.owner_id = p.id " if p and "owner_id" in t else "") + ("LEFT JOIN site s ON t.vhost_id = s.id" if s and "vhost_id" in t else "")
    return {"requetes": ["SELECT %s FROM task t %s ORDER BY t.id" % (", ".join(champs), jointures)]}

def forme_taches(jeux, options):
    return [{"id": r[0], "planification": " ".join(_t(x) or "*" for x in r[1:6]), "commande": _masquer(r[6]), "actif": _vrai(r[7]), "commentaire": _t(r[8]), "cree": _t(r[9])[:19],
             "compte": _t(r[10]), "site": _t(r[11])} for r in jeux[0]]

def plan_journal_panneau(schema, options):
    q = _cols(schema, "queue_event")
    if not q:
        return _absente("queue_event")
    limite = max(1, min(500, _n(options.get("limite")) or 100))
    champs = ", ".join([_c(q, "q", "id", "0"), _c(q, "q", "created_at"), _c(q, "q", "name"), _c(q, "q", "type"), _c(q, "q", "action"), _c(q, "q", "owner"), _c(q, "q", "status"),
                        _c(q, "q", "ip"), _c(q, "q", "description")])
    return {"requetes": ["SELECT %s FROM queue_event q ORDER BY q.id DESC LIMIT %d" % (champs, limite)]}

def forme_journal_panneau(jeux, options):
    return [{"id": r[0], "date": _t(r[1])[:19], "nom": _t(r[2]), "type": _t(r[3]), "action": _t(r[4]), "par": _t(r[5]), "etat": _t(r[6]), "ip": _t(r[7]), "detail": _t(r[8])[:300]} for r in jeux[0]]

PLANS = {"utilisateurs": plan_utilisateurs, "sites": plan_sites, "bases": plan_bases, "ftp": plan_ftp, "mail": plan_mail, "dns": plan_dns, "services": lambda schema, options: {"requetes": []}, "backends": plan_backends, "jetons_api": plan_jetons_api, "notifications_panneau": plan_notifications_panneau, "courrier_sortant": plan_courrier_sortant, "limites": plan_limites, "comptes_avances": plan_comptes_avances, "alias_mail": plan_alias_mail, "taches": plan_taches, "journal_panneau": plan_journal_panneau}

FORMES = {"utilisateurs": forme_utilisateurs, "sites": forme_sites, "bases": forme_bases, "ftp": forme_ftp, "mail": forme_mail, "dns": forme_dns, "services": forme_services, "backends": forme_backends, "jetons_api": forme_jetons_api, "notifications_panneau": forme_notifications_panneau, "courrier_sortant": forme_courrier_sortant, "limites": forme_limites, "comptes_avances": forme_comptes_avances, "alias_mail": forme_alias_mail, "taches": forme_taches, "journal_panneau": forme_journal_panneau}

def planifier(op, schema, options):
    return PLANS[op](schema, options)

def mettre_en_forme(op, jeux, options):
    return FORMES[op](jeux, options)

def point_lecture(entree):
    """Le point d'évolution `lecture` (contrat 1.0) : la lecture d'une famille de données du panneau en DEUX temps, le nexus faisant les entrées-sorties.
    Phase « plan » : le schéma de CETTE version du panneau en entrée, les requêtes à poser en sortie. Phase « forme » : les lignes lues en entrée, la valeur mise en forme en sortie."""
    op, schema, options = entree["op"], entree["schema"], entree["options"]
    if entree["phase"] == "plan":
        return planifier(op, schema, options)
    return {"valeur": mettre_en_forme(op, entree["jeux"], options)}

# ▲▲▲ FIN BORNE EC ▲▲▲

# ═══ EXPLICATIF CN / EC ═══════════════════════════════════════════════════════
# EC : `point_lecture(entree)` est le point d'évolution. Les fonctions du fichier d'origine dont il dépend sont COPIÉES ici : une EC ne peut importer que la bibliothèque standard pure.
#      L'évolution peut en remplacer le corps ; elle ne peut changer ni la signature ni la forme de la sortie.
# CN : appelée par la façade de fastpanel (CN_module.py) par ctx.point, qui ne transmet que les champs utiles.
# LIEN : contrat dans contrats/CN_lecture.json ; corpus doré dans contrats/CN_lecture.corpus.json (sorties de l'ancien code, données synthétiques).
