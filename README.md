# ODC Sénégal · Back-end

API Flask de la plateforme ODC Sénégal, avec une base MongoDB (via MongoEngine).

## Démarrage en local

```bash
.venv/bin/python run.py
```

L’API répond sur [localhost:5000/health](http://localhost:5000/health). Par défaut, elle utilise MongoDB sur `localhost:27017` ; pour une autre instance, renseigne `MONGO_URI` dans `.env`.

Avec `EMBEDDED_EMAIL_WORKER=true` dans `.env`, le serveur local envoie lui-même les e-mails mis en file (convocations, plannings, résultats). Sinon, lance `.venv/bin/python email_worker.py` dans un autre terminal. En production, l’envoi est assuré par le service `email-worker` dédié.

Si l’environnement virtuel `.venv` est absent :

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## Déploiement · après une mise à jour du code

Après avoir mis à jour le code en production, lance une fois, depuis ce dossier :

```bash
.venv/bin/python migrate_interview_assignments.py
```

Cette commande :

- crée les index MongoDB manquants, dont celui qui empêche un candidat d’être inscrit dans deux Bootcamps d’une même campagne ;
- déplace les affectations des entretiens (validateur, horaire) des référentiels vers les fiches d’entretien.

Elle ne supprime aucune donnée et peut être relancée sans risque : les référentiels déjà convertis sont ignorés. Sans elle, chaque référentiel est converti à sa première ouverture, mais les nouveaux index ne sont pas garantis.

Pour créer uniquement les index, sans conversion : `.venv/bin/python ensure_critical_indexes.py`.

### Pourquoi ces index

Sans index, MongoDB parcourt toute une collection à chaque recherche : les pages ralentissent quand les candidats s’accumulent.

| Index | Rôle |
|---|---|
| Fiches d’entretien : référentiel + validateur | Candidats et compteurs par validateur (page du référentiel, Mes entretiens, planning des validateurs) |
| Fiches d’entretien : validateur + horaire | Agenda d’un validateur dans tous les référentiels, pour éviter deux entretiens à la même heure |
| Participants des Bootcamps : campagne + référentiel + candidat (unique) | La base refuse d’inscrire un candidat dans deux Bootcamps d’une même campagne, même en cas d’actions simultanées |
| Bootcamps : référentiel + campagne, coach | Liste des Bootcamps d’un référentiel et espace Mes bootcamps d’un coach |

## Tests

```bash
TEST_LOCAL_MONGO=1 .venv/bin/python -m unittest discover -s tests -t .
```

`TEST_LOCAL_MONGO=1` active les tests d’intégration, qui créent puis suppriment une base temporaire sur le MongoDB local.
