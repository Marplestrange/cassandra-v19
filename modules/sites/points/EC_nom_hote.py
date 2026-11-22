# ══════════════════════════════════════════════════════════════════════════════
# TITRE      : Sites : Le nom d'hôte seul : sans protocole, chemin, requête, identifiants, port ni point final ; « www. » est le même site (référence)
# LICENCE    : AGPL-3.0
# AUTEUR     : Atek Drisse
# GIT        : github.com/Marplestrange
# MAIL       : marplestrange@cassandra.center
# MODULE     : sites
# ZONE       : EC
# RUNTIME    : python
# VERSION CN : néant
# VERSION EC : EC0 (référence 0.3.0)  #340a55
# HÔTE CN    : CN_module.py · nom_hote @1.0
# RÔLE       : Le nom d'hôte seul : sans protocole, chemin, requête, identifiants, port ni point final ; « www. » est le même site.
# MÉTHODE    : fonction pure extraite automatiquement du nexus : la fermeture est copiée mot pour mot ; le corpus vient des appels littéraux du dépôt et d'une synthèse par type.
# ══════════════════════════════════════════════════════════════════════════════
# ▼▼▼ BORNE EC point=nom_hote contrat=@1.0 version=EC0 empreinte=340a55 ▼▼▼

def nom_hote(d):
    """Le nom d'hôte seul : sans protocole, chemin, requête, identifiants, port ni point final ; « www. » est le même site."""
    d = (d or "").strip().lower()
    for p in ("http://", "https://"):
        if d.startswith(p):
            d = d[len(p):]
    for sep in "/?#":
        d = d.split(sep)[0]
    d = d.rsplit("@", 1)[-1]
    if d.count(":") == 1:
        d = d.split(":")[0]
    d = d.rstrip(".")
    return d[4:] if d.startswith("www.") else d

def point_nom_hote(entree):
    """Le point d'évolution `nom_hote` (contrat 1.0)."""
    return {"valeur": nom_hote(entree["d"])}

# ▲▲▲ FIN BORNE EC ▲▲▲

# ═══ EXPLICATIF CN / EC ═══════════════════════════════════════════════════════
# EC : `point_nom_hote(entree)` est le point d'évolution. Les fonctions du fichier d'origine dont il dépend sont COPIÉES ici : une EC ne peut importer que la bibliothèque standard pure.
#      L'évolution peut en remplacer le corps ; elle ne peut changer ni la signature ni la forme de la sortie.
# CN : appelée par la façade de sites (CN_module.py) par ctx.point, qui ne transmet que les champs utiles.
# LIEN : contrat dans contrats/CN_nom_hote.json ; corpus doré dans contrats/CN_nom_hote.corpus.json (sorties de l'ancien code, données synthétiques).
