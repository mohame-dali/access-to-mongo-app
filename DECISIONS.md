# Décisions de Refactorisation - TransformDB

**Date** : 2026-10-30

---

## Étape 0 : Sauvegarde Initiale
**Statut** : ✅ TERMINÉE
**Date** : 2026-10-30 05:09-05:10

**Backups créés dans `backups/`** :
- `app.py.20261030_0509.avant_etape_0` - Version originale de app.py (292 lignes)
- `app.txt.20261030_0509.avant_etape_0` - Version alternative de app.txt (247 lignes)
- `templates.20261030_0510.avant_etape_0/` - Dossier templates original

**Vérification** : Application importée avec succès après backup

---

## Étape 1 : Création de requirements.txt
**Statut** : ✅ TERMINÉE
**Date** : 2026-10-30 05:12

**Fichier créé** : `requirements.txt`

**Dépendances directes identifiées (versions exactes)** :
- Flask==3.1.0
- pandas==2.2.3
- pymongo==10.10.10.10
- python-dateutil==2.9.0.post0

**Backup** : `requirements.txt.20261030_0512.apres_etape_1`

**Vérification** : Application importée avec succès, toutes les dépendances déjà satisfaites

---

## Étape 2 : Analyse de app.txt vs app.py
**Statut** : ✅ ANALYSE TERMINÉE
**Date** : 2026-10-30 05:13

**Décision** : CONSERVER app.txt temporairement

**Raison** :
app.txt n'est PAS un simple doublon. C'est une version alternative avec une approche différente pour la gestion des départements :

- **app.py (version active)** :
  - Utilise `DEPARTMENT_IDS` hardcodés (lignes 29-35)
  - Fonction `get_department_object()` avec IDs hardcodés
  - Cas spécial "التخبير" codé en dur dans `transform_incoming_record()` (lignes 207-214)
  - SECRET_KEY = 'dgdgdgkdgkdgkgd'

- **app.txt (version alternative)** :
  - PAS de `DEPARTMENT_IDS`
  - Fonction `get_department()` avec requêtes DB dynamiques : `db.departments.find_one({'name': normalized_name})`
  - Fallback vers PKI si département non trouvé
  - PAS de logique spéciale pour "التخبير"
  - SECRET_KEY = 'your-secret-key-here'

**Version active confirmée** :
- Processus : `python app.py` (PID 46632, 46655)
- config.txt : `python app.py`

**Action prise** : NE PAS supprimer app.txt maintenant

---

## Décision Future : Choix de l'Approche pour les Départements

**À traiter après Étape 10 (Refactor en modules)**

À la fin de la refactorisation, décider quelle approche conserver pour la gestion des départements :

1. **Approche app.py (actuelle)** : IDs hardcodés + cas spécial codé
   - Avantages : Plus rapide (pas de requêtes DB), déterministe
   - Inconvénients : Modification nécessite redéploiement, IDs spécifiques à une instance MongoDB

2. **Approche app.txt (alternative)** : Requêtes DB dynamiques + fallback
   - Avantages : Plus flexible, portable entre instances, fallback automatique
   - Inconvénients : Plus lent (requêtes N+1 à corriger), dépend de la DB

**Contexte des étapes 5-8** :
- Étape 5 : Externaliser DEPARTMENT_MAPPING et DEPARTMENT_IDS dans config.py
- Étape 6 : Externaliser ObjectIds dans config.py
- Étape 7 : Externaliser cas "التخبير" dans config.py
- Étape 8 : Corriger N+1 (cache départements) - rendra l'approche app.txt viable

**Recommandation provisoire** :
Hybride - utiliser l'approche app.txt (requêtes DB) mais avec cache (étape 8) pour éviter N+1, et garder le fallback PKI. L'approche app.py (hardcodé) peut être gardée comme fallback si la DB n'est pas accessible.

---

## Plan de Suppression de app.txt

**Condition** : Après Étape 10 (Refactor en modules terminé)

**Critères de décision** :
1. Si l'approche hybride (requêtes DB + cache) fonctionne bien → supprimer app.py et renommer app.txt en app.py
2. Si l'approche hardcodée est préférée → supprimer app.txt
3. Si les deux approches sont utiles → documenter les deux dans un fichier DEPARTMENT_APPROACHES.md

**Fichiers à supprimer à la fin** :
- `app.txt` (ou `app.py` selon décision)
- Backup de décision dans `backups/`

---

## Notes

- Tous les backups sont dans `backups/` avec horodatage
- Chaque étape est réversible via les backups
- Aucune modification de sécurité n'est effectuée pendant cette refactorisation
