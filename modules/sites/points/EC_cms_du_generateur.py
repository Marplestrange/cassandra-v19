# ══════════════════════════════════════════════════════════════════════════════
# TITRE      : Sites : Le CMS que la page déclare d'elle-même (<meta name="generator">), ou None : pour un site hors de la machine, c'est tout ce qu'on peut en savoir sans y entrer (référence)
# LICENCE    : AGPL-3.0
# AUTEUR     : Atek Drisse
# GIT        : github.com/Marplestrange
# MAIL       : marplestrange@cassandra.center
# MODULE     : sites
# ZONE       : EC
# RUNTIME    : python
# VERSION CN : néant
# VERSION EC : EC0 (référence 0.3.0)  #35651a
# HÔTE CN    : CN_module.py · cms_du_generateur @1.0
# RÔLE       : Le CMS que la page déclare d'elle-même (<meta name="generator">), ou None : pour un site hors de la machine, c'est tout ce qu'on peut en savoir sans y entrer.
# MÉTHODE    : fonction pure extraite automatiquement du nexus : la fermeture est copiée mot pour mot ; le corpus vient des appels littéraux du dépôt et d'une synthèse par type.
# ══════════════════════════════════════════════════════════════════════════════
# ▼▼▼ BORNE EC point=cms_du_generateur contrat=@1.0 version=EC0 empreinte=35651a ▼▼▼
import re

CMS_DECLARES = (("wordpress", "WordPress"), ("joomla", "Joomla"), ("drupal", "Drupal"), ("prestashop", "PrestaShop"), ("nextcloud", "Nextcloud"), ("typo3", "TYPO3"), ("spip", "SPIP"),
                ("dotclear", "Dotclear"), ("ghost", "Ghost"), ("hugo", "Hugo"), ("jekyll", "Jekyll"), ("gatsby", "Gatsby"), ("wix", "Wix"), ("shopify", "Shopify"),
                ("squarespace", "Squarespace"), ("webflow", "Webflow"), ("dolibarr", "Dolibarr"), ("matomo", "Matomo"), ("mediawiki", "MediaWiki"), ("discourse", "Discourse"))

def cms_du_generateur(generateur):
    """Le CMS que la page déclare d'elle-même (<meta name="generator">), ou None : pour un site hors de la machine, c'est tout ce qu'on peut en savoir sans y entrer."""
    g = (generateur or "").strip()
    bas = g.lower()
    for cle, nom in CMS_DECLARES:
        if cle in bas:
            v = re.search(r"\d+(?:\.\d+)+", g)
            return {"type": nom, "version": v.group(0) if v else "", "theme": "", "extensions": None, "source": "page"}
    return None

def point_cms_du_generateur(entree):
    """Le point d'évolution `cms_du_generateur` (contrat 1.0)."""
    return {"valeur": cms_du_generateur(entree["generateur"])}

# ▲▲▲ FIN BORNE EC ▲▲▲

# ═══ EXPLICATIF CN / EC ═══════════════════════════════════════════════════════
# EC : `point_cms_du_generateur(entree)` est le point d'évolution. Les fonctions du fichier d'origine dont il dépend sont COPIÉES ici : une EC ne peut importer que la bibliothèque standard pure.
#      L'évolution peut en remplacer le corps ; elle ne peut changer ni la signature ni la forme de la sortie.
# CN : appelée par la façade de sites (CN_module.py) par ctx.point, qui ne transmet que les champs utiles.
# LIEN : contrat dans contrats/CN_cms_du_generateur.json ; corpus doré dans contrats/CN_cms_du_generateur.corpus.json (sorties de l'ancien code, données synthétiques).
