from collections import Counter
"""Optional real-Mongo checks: TEST_LOCAL_MONGO=1, isolated disposable database."""

import os
import re
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from bson import ObjectId
from flask import Flask
from mongoengine import connect, disconnect

from app.models.candidature import Candidature
from app.models.candidature_campaign import CandidatureCampaign
from app.models.email_job import EmailJob
from app.models.interview import InterviewCampaign, InterviewEvaluation, InterviewSlot
from app.models.user import User
from app.routes.interview_routes import interview_bp, interview_public_bp
from app.routes.admin_routes import admin_bp
from app.services.interviews.evaluation_service import InterviewEvaluationService
from app.services.interviews.availability import InterviewPresenceAlerts, PRESENCE_ALERT_KIND
from app.services.interviews.questionnaire import generate_questions
from app.services.interviews.query_service import InterviewQueryService
from app.services.interviews.referential_service import InterviewInvitationOutbox, ValidatorScheduleOutbox


@unittest.skipUnless(os.getenv("TEST_LOCAL_MONGO") == "1", "requires local MongoDB")
class InterviewAccessIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_name = "odc_interview_access_test_" + uuid4().hex
        cls.addClassCleanup(disconnect)
        host = os.getenv("TEST_INTERVIEW_MONGO_URI", "mongodb://127.0.0.1:27017")
        cls.connection = connect(cls.db_name, host=host, serverSelectionTimeoutMS=3000)
        cls.connection.admin.command("ping")
        cls.addClassCleanup(cls.connection.drop_database, cls.db_name)

    def setUp(self):
        InterviewEvaluation.drop_collection()
        InterviewSlot.drop_collection()
        InterviewCampaign.drop_collection()
        self.now = datetime(2026, 10, 19, 12)
        self.admin = SimpleNamespace(
            id=ObjectId(), admin_type="competences", is_admin=True, is_active=True,
            email="jury@example.com",
            profile_data={"admin_scope": "interview_member", "interview_role": "filter"},
            first_name="Awa", last_name="Diop",
        )
        self.query = InterviewQueryService(now=lambda: self.now)
        self.evaluations = InterviewEvaluationService(query_service=self.query, now=lambda: self.now)
        self.campaign = InterviewCampaign(name="Access test", formation="data").save()
        self.slots = {}
        self.records = {}
        for name, start, end in (
            ("past", -2, -1), ("current", -1, 1), ("future", 1, 2),
        ):
            slot = InterviewSlot(
                campaign_id=str(self.campaign.id), label=name, formation="data",
                start_at=self.now + timedelta(hours=start), end_at=self.now + timedelta(hours=end),
                assigned_filter_ids=[str(self.admin.id)],
            ).save()
            self.slots[name] = slot
            self.records[name] = InterviewEvaluation(
                campaign_id=str(self.campaign.id), slot_id=str(slot.id),
                candidature_id=str(ObjectId()), candidate_snapshot={"email": name + "@example.com"},
            ).save()
        app = Flask(__name__)
        app.register_blueprint(interview_bp, url_prefix="/api/admin")
        app.register_blueprint(interview_public_bp, url_prefix="/api/interviews")
        app.register_blueprint(admin_bp, url_prefix="/api/admin")
        self.client = app.test_client()
        self.auth = patch("app.utils.auth_decorators.AuthService.verify_token", return_value=self.admin)
        self.auth.start()
        self.addCleanup(self.auth.stop)
        for name, service in (("query_service", self.query), ("evaluation_service", self.evaluations)):
            patched = patch("app.routes.interview_routes." + name, service)
            patched.start()
            self.addCleanup(patched.stop)
        self.headers = {"Authorization": "Bearer access-test"}

    def get(self, path):
        return self.client.get("/api/admin/interviews/" + path, headers=self.headers)

    def test_capabilities_return_only_assigned_interviews_of_the_current_edition(self):
        source = CandidatureCampaign(
            title="Current", promotion="Current", formation="all", status="published",
            start_at=self.now - timedelta(hours=1), end_at=self.now + timedelta(hours=1),
        ).save()
        previous = CandidatureCampaign(
            title="Previous", promotion="Previous", formation="all", status="archived",
            start_at=self.now - timedelta(days=370), end_at=self.now - timedelta(days=350),
        ).save()
        self.addCleanup(source.delete)
        self.addCleanup(previous.delete)
        self.campaign.update(set__candidature_campaign_id=str(source.id))
        old_workspace = InterviewCampaign(name="Previous interviews", formation="data",
                                          candidature_campaign_id=str(previous.id)).save()
        self.admin.profile_data["interview_role"] = "validator"
        validator_id = str(self.admin.id)
        self.slots["past"].update(set__campaign_id=str(old_workspace.id), set__assigned_validator_ids=[validator_id])
        self.slots["future"].update(set__assigned_validator_ids=[str(ObjectId())])

        # Membership in the old edition or a filter assignment in this edition is insufficient.
        response = self.get("capabilities")
        self.assertEqual(200, response.status_code, response.json)
        self.assertEqual({"is_interview_member": True, "can_manage_questions": False,
                          "validator_campaign_ids": []}, response.json["data"])

        for slot_name in ("current", "future"):
            self.slots[slot_name].update(set__assigned_validator_ids=[validator_id])
        response = self.get("capabilities")
        self.assertEqual(200, response.status_code, response.json)
        self.assertEqual({"is_interview_member": True, "can_manage_questions": True,
                          "validator_campaign_ids": [str(self.campaign.id)]}, response.json["data"])

    def test_interviews_default_to_published_campaign_even_after_registrations_close(self):
        now = datetime.utcnow()
        formation = "dev-web-mobile"
        past = CandidatureCampaign(
            title="Campagne publiée clôturée", formation=formation, status="published",
            start_at=now - timedelta(days=12), end_at=now - timedelta(days=4),
        ).save()
        archived = CandidatureCampaign(
            title="Campagne archivée", formation=formation, status="archived",
            start_at=now - timedelta(days=3), end_at=now - timedelta(days=1),
        ).save()
        upcoming = CandidatureCampaign(
            title="Campagne publiée à venir", formation=formation, status="published",
            start_at=now + timedelta(days=1), end_at=now + timedelta(days=8),
        ).save()
        for campaign in (past, archived, upcoming):
            self.addCleanup(campaign.delete)
        previous = InterviewCampaign(
            name="Entretiens de la promotion précédente", formation=formation,
            referential_key=f"{formation}:{archived.id}", candidature_campaign_id=str(archived.id),
            distribution={"revision": 7, "validators": {"v1": {
                "slot_id": str(ObjectId()), "candidates": [str(ObjectId())], "slots": {},
            }}},
        ).save()
        previous_document = InterviewCampaign._get_collection().find_one({"_id": previous.id})

        administrator = SimpleNamespace(id=ObjectId(), admin_type="super_admin", is_admin=True, profile_data={})
        with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=administrator):
            overview = self.get("overview")
            self.assertEqual(200, overview.status_code, overview.json)
            row = next(item for item in overview.json["data"] if item["formation"] == formation)
            self.assertEqual((str(past.id), "closed"),
                             (row["candidature_campaign"]["id"], row["candidature_campaign"]["lifecycle_status"]))
            detail = f"referentials/{formation}"
            current = self.get(detail).json["data"]
            self.assertEqual(str(past.id), current["candidature_campaign"]["id"])
            self.assertEqual("", current["workspace_id"])
            self.assertFalse(current["read_only"])
            history = self.get(f"{detail}?campaign_id={archived.id}")
            self.assertEqual(400, history.status_code)
            blocked = self.client.post(f"/api/admin/interviews/{detail}", headers=self.headers, json={
                "action": "prepare_questions", "campaign_id": str(archived.id),
            })
            self.assertEqual(400, blocked.status_code, blocked.json)
            archived.update(
                set__status="published", set__start_at=now - timedelta(days=380), set__end_at=now - timedelta(days=370),
            )
            previous_promotion = self.get(f"{detail}?campaign_id={archived.id}")
            self.assertEqual(400, previous_promotion.status_code)
            blocked = self.client.post(f"/api/admin/interviews/{detail}", headers=self.headers, json={
                "action": "prepare_questions", "campaign_id": str(archived.id),
            })
            self.assertEqual(400, blocked.status_code, blocked.json)
            archived.update(set__status="archived")
            self.assertEqual(previous_document, InterviewCampaign._get_collection().find_one({"_id": previous.id}))
            self.assertEqual(0, InterviewEvaluation.objects(campaign_id=str(previous.id)).count())
            self.assertFalse(InterviewCampaign.objects(candidature_campaign_id=str(past.id)).first())

            past.update(set__status="archived")
            self.assertIsNone(self.get(detail).json["data"]["candidature_campaign"])
            self.assertNotIn(formation, [item["formation"] for item in self.get("overview").json["data"]])
            response = self.client.post(f"/api/admin/interviews/{detail}", headers=self.headers, json={
                "action": "links", "revision": 0, "campaign_id": str(upcoming.id),
                "links": ["https://teams.microsoft.com/l/meetup-join/test"],
            })
            self.assertEqual(400, response.status_code, response.json)

            upcoming.update(set__status="draft")
            self.assertIsNone(self.get(detail).json["data"]["candidature_campaign"])
            self.assertNotIn(formation, [item["formation"] for item in self.get("overview").json["data"]])

    def test_validator_can_change_password_and_rotate_sessions(self):
        self.auth.stop()
        self.client.application.config["JWT_SECRET_KEY"] = "interview-access-integration-secret"
        validator = User(
            email="password-validator@example.com", profile_type="student",
            is_admin=True, admin_type="competences",
            profile_data={"admin_scope": "interview_member", "interview_role": "validator"},
        )
        initial = "initial-test-password"
        replacement = "replacement-test-password"
        validator.set_password(initial)

        login_path = "/api/admin/login"
        login = self.client.post(login_path, json={"email": validator.email, "password": initial})
        self.assertEqual(200, login.status_code)
        headers = {"Authorization": "Bearer " + login.json["token"]}
        path = "/api/admin/me/password"
        change = {"current_password": initial, "new_password": replacement}

        self.assertEqual(401, self.client.patch(path, json=change).status_code)
        self.assertEqual(400, self.client.patch(path, headers=headers, json={
            **change, "current_password": "incorrect-password",
        }).status_code)
        self.assertEqual(400, self.client.patch(path, headers=headers, json={
            **change, "new_password": "short",
        }).status_code)
        response = self.client.patch(path, headers=headers, json=change)
        self.assertEqual(200, response.status_code)
        self.assertEqual(401, self.client.patch(path, headers=headers, json=change).status_code)
        self.assertEqual(401, self.client.post(login_path, json={
            "email": validator.email, "password": initial,
        }).status_code)
        self.assertEqual(200, self.client.post(login_path, json={
            "email": validator.email, "password": replacement,
        }).status_code)
        new_headers = {"Authorization": "Bearer " + response.json["token"]}
        self.assertEqual(200, self.client.get(
            "/api/admin/interviews/capabilities", headers=new_headers,
        ).status_code)

    def test_direct_campaign_uses_linked_or_unlinked_candidates_inside_its_window(self):
        start = self.now - timedelta(days=2)
        source = CandidatureCampaign(
            title="Source", formation="data", status="published", start_at=start, end_at=self.now,
        ).save()
        overlap = CandidatureCampaign(
            title="Overlap", formation="all", status="archived",
            start_at=self.now - timedelta(days=1), end_at=self.now,
        ).save()
        self.campaign.candidature_campaign_id = str(source.id)
        self.campaign.status = "active"
        self.campaign.save()

        for name, formation, campaign_id, created_at in (
            ("linked", "data", str(source.id), self.now),
            ("other", "data", str(overlap.id), start),
            ("historical", "data", None, start),
            ("ambiguous", "data", None, self.now),
            ("outside", "data", None, start - timedelta(days=1)),
            ("wrong-training", "hackeuses", str(source.id), start),
            ("other-site", "data", str(source.id), start),
            ("unknown-site", "data", str(source.id), start),
        ):
            Candidature(
                first_name=name, last_name="Diop", email=f"{name}@example.com", phone="+221771234567",
                date_of_birth=datetime(2000, 10, 19).date(), place_of_birth="Dakar", gender="male",
                cni_or_passport_number=name, nationality="Sénégal", region_of_residence="Thiès" if name == "linked" else "Dakar",
                training_site={"other-site": "thies", "unknown-site": ""}.get(name, "dakar"),
                computer_skills=True, available_for_10_months=True, desired_training=formation,
                accept_conditions=True, candidature_campaign_id=campaign_id, created_at=created_at,
            ).save()

        candidates = self.evaluations._planning_candidates(self.campaign)
        self.assertEqual(["historical", "linked"], [candidate.first_name for candidate in candidates])
        source.update(set__formation="dev-data", set__status="published")
        overlap.update(set__status="draft")
        Candidature.objects(first_name__in=["historical", "ambiguous", "outside"]).update(
            set__candidature_campaign_id=str(source.id),
        )
        Candidature.objects(first_name="other").update(set__candidature_campaign_id=str(source.id))

        self.assertEqual(403, self.get("overview").status_code)
        administrator = SimpleNamespace(id=ObjectId(), admin_type="super_admin", is_admin=True, is_active=True, profile_data={})
        with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=administrator):
            overview = self.get("overview")
            scoped = self.get("bootstrap?formation=dev-data")
            chosen = self.get(f"overview?campaign_id={source.id}")
            unknown = self.get(f"overview?campaign_id={ObjectId()}")

        self.assertEqual(200, chosen.status_code, chosen.json)
        self.assertEqual(["dev-data"], [row["formation"] for row in chosen.json["data"]])
        self.assertEqual(str(source.id), chosen.json["data"][0]["candidature_campaign"]["id"])
        self.assertIn(str(source.id), {item["id"] for item in overview.json["campaigns"]})
        self.assertEqual(400, unknown.status_code)

        self.assertEqual(200, overview.status_code, overview.json)
        data = next(row for row in overview.json["data"] if row["formation"] == "dev-data")
        self.assertEqual((5, 0, 0, 5, 0), tuple(data[key] for key in ("eligible", "assigned", "completed", "remaining", "validators")))
        self.assertEqual(200, scoped.status_code, scoped.json)
        self.assertEqual({"past", "current", "future"}, {slot["label"] for slot in scoped.json["data"]["slots"]})

        path = "/api/admin/interviews/referentials/dev-data"
        transport = Mock(is_configured=True)
        transport.send_html.return_value = {"sent": True}
        with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=administrator):
            members_path = "/api/admin/interview-members"
            ids = []
            with patch("app.routes.admin_routes._send_member_credentials", return_value={"sent": False}):
                for index, role, formation_code in (
                    (1, "validator", "dev-data"), (2, "validator", "dev-data"),
                    (3, "validator", "dev-web-mobile"), (4, "coach", "dev-data"),
                ):
                    created = self.client.post(members_path, headers=self.headers, json={
                        "email": f"referential-validator-{index}@example.com", "first_name": "Membre",
                        "last_name": str(index), "role": role, "formations": [formation_code],
                    })
                    self.assertEqual(201, created.status_code)
                    ids.append(created.json["data"]["id"])
            validators = ids[:2]
            state = self.client.get(path, headers=self.headers).json["data"]
            self.assertEqual((0, 5), (state["assigned"], state["eligible"]))
            self.assertEqual(set(validators), {row["id"] for row in state["available_validators"]})

            def action(name, **values):
                return self.client.post(path, headers=self.headers, json={"action": name, **values})

            links = [f"https://teams.microsoft.com/l/meetup-join/example-{index}" for index in (1, 2, 3)]
            self.assertEqual(400, action("settings", revision=0, validators=ids).status_code)
            self.assertEqual(200, action("settings", revision=0, validators=validators).status_code)
            selected = self.get("referentials/dev-data").json["data"]["validators"]
            self.assertEqual({validator_id: None for validator_id in validators},
                             {row["id"]: row["teams_url"] for row in selected})
            self.assertEqual(400, action("links", revision=1, links=[links[0], links[0]]).status_code)
            self.assertEqual(200, action("links", revision=1, links=links).status_code)
            schedule = {
                "start_date": "2035-12-03", "day_start": "09:00", "day_end": "10:00", "duration": 20,
                "breaks": [{"start": "09:20", "end": "09:40"}], "skip_weekends": True,
            }
            self.assertEqual(400, action("dispatch", revision=2, per_validator=2, schedule=schedule, preview=True).status_code)
            self.assertEqual(200, action("assign_links", revision=2).status_code)
            self.assertEqual(400, action("dispatch", revision=3, per_validator=2, schedule=schedule).status_code)
            preview = action("dispatch", revision=3, per_validator=2, schedule=schedule, preview=True)
            self.assertEqual(200, preview.status_code, preview.json)
            planned = preview.json["data"]
            self.assertEqual((True, 4, 1), (planned["preview"], planned["new_assignments"], planned["unassigned"]))
            self.assertEqual([["2035-12-03T09:00", "2035-12-03T09:40"]] * 2,
                             [[row["at"] for row in item["candidates"]] for item in planned["validators"]])
            self.assertEqual(0, self.client.get(path, headers=self.headers).json["data"]["assigned"])
            dispatch = action("dispatch", revision=3, per_validator=2, schedule=schedule, seed=planned["seed"])
            self.assertEqual(200, dispatch.status_code, dispatch.json)
            self.assertEqual((False, 4, 1), (dispatch.json["data"]["preview"], dispatch.json["data"]["new_assignments"], dispatch.json["data"]["unassigned"]))
            self.assertEqual(
                [(item["first"], item["last"]) for item in planned["validators"]],
                [(item["first"], item["last"]) for item in dispatch.json["data"]["validators"]],
            )
            self.assertEqual(409, action("dispatch", revision=3, per_validator=2, schedule=schedule, seed=planned["seed"]).status_code)
            before = self.get("referentials/dev-data").json["data"]
            current = {row["id"]: row["teams_url"] for row in before["validators"]}
            spare = next(link for link in links if link not in current.values())
            self.assertEqual(400, action("set_link", revision=4, validator_id=validators[0], teams_url=current[validators[1]]).status_code)
            self.assertEqual(400, action("set_link", revision=4, validator_id=validators[0], teams_url="https://example.com/meet").status_code)
            changed = action("set_link", revision=4, validator_id=validators[0], teams_url=spare)
            self.assertEqual(200, changed.status_code, changed.json)
            self.assertEqual(spare, InterviewSlot.objects(assigned_validator_ids=validators[0]).get().teams_url)
            self.assertEqual(
                {(datetime(2035, 12, 3, 9), 20): 2, (datetime(2035, 12, 3, 9, 40), 20): 2},
                Counter((row.scheduled_at, row.scheduled_minutes) for row in InterviewEvaluation.objects(scheduled_at__ne=None)),
            )
            state = self.client.get(path, headers=self.headers).json["data"]
            self.assertEqual(schedule, state["schedule"])
            self.assertEqual({"assigned"}, {row["status"] for row in state["candidates"] if row["validator"]})
            self.assertEqual({"unassigned"}, {row["status"] for row in state["candidates"] if not row["validator"]})
            self.assertEqual(0, state["available_links"])
            self.assertEqual(4, state["remaining_to_notify"])
            self.assertEqual([2, 2], [row["assigned"] for row in state["validators"]])
            used_links = {row["teams_url"] for row in state["validators"]}
            self.assertEqual(2, len(used_links))
            self.assertTrue(used_links < set(links))
            self.assertEqual(4, sum(bool(row["evaluation_id"]) for row in state["candidates"]))
            self.assertTrue(all(row["candidate_snapshot"]["computer_skills"] for row in state["candidates"]))

            groups = self.get("referentials/dev-data?groups_only=true").json["data"]
            self.assertEqual([], groups["candidates"])
            self.assertEqual({validators[0]: 2, validators[1]: 2, "unassigned": 1}, {
                row["id"]: row["count"] for row in groups["candidate_groups"]
            })
            first_group = self.get(f"referentials/dev-data?group={validators[0]}&page=99").json["data"]
            self.assertEqual((2, 1, 25), (first_group["total"], first_group["page"], first_group["page_size"]))
            self.assertEqual({"Membre 1"}, {row["validator"] for row in first_group["candidates"]})
            unassigned = self.get("referentials/dev-data?group=unassigned").json["data"]["candidates"]
            self.assertEqual([None], [row["validator"] for row in unassigned])
            search = first_group["candidates"][0]["candidate_snapshot"]["email"]
            filtered = self.client.get(path, query_string={"groups_only": "true", "search": search}, headers=self.headers).json["data"]
            self.assertEqual([{"id": validators[0], "name": "Membre 1", "count": 1}], filtered["candidate_groups"])

            with patch("app.services.email_outbox.EmailTransport", return_value=transport):
                self.assertEqual(400, action("notify", revision=5, confirmed=False).status_code)
                for _ in range(2):
                    queued = action("notify", revision=5, confirmed=True)
                    self.assertEqual(200, queued.status_code, queued.json)
                    self.assertEqual(4, queued.json["data"]["queued"])
                self.assertEqual(4, EmailJob.objects(batch_key=state["workspace_id"]).count())
                self.assertTrue(InterviewInvitationOutbox().run_once())
                sent = EmailJob.objects(batch_key=state["workspace_id"], status="sent").get()
                person = next(row for row in state["candidates"] if row["id"] == sent.candidate_id)
                validator = next(row for row in state["validators"] if row["name"] == person["validator"])
                recipients, _, message = transport.send_html.call_args.args
                self.assertEqual([person["candidate_snapshot"]["email"]], recipients)
                self.assertIn(validator["teams_url"], message)
                self.assertIn(datetime.fromisoformat(person["scheduled_at"]).strftime("%d/%m/%Y à %Hh%M"), message)
                self.assertIn("Durée prévue : 20 minutes", message)
                convened = self.get(f"referentials/dev-data?group={validators[validators.index(next(row['id'] for row in state['validators'] if row['name'] == person['validator']))]}").json["data"]["candidates"]
                self.assertEqual("convened", next(row["status"] for row in convened if row["id"] == sent.candidate_id))
                self.assertNotIn(next(link for link in links if link != validator["teams_url"]), message)

            locked = action("set_link", revision=5, validator_id=validators[0], teams_url=current[validators[0]])
            self.assertEqual(409, locked.status_code, locked.json)
            self.assertEqual(400, action("notify_validators", revision=5).status_code)
            with patch("app.services.email_outbox.EmailTransport", return_value=transport):
                planning = action("notify_validators", confirmed=True).json["data"]
                self.assertEqual((2, 0), (planning["queued_now"], planning["unchanged"]))
                again = action("notify_validators", confirmed=True).json["data"]
                self.assertEqual((0, 2), (again["queued_now"], again["unchanged"]))
            job = EmailJob.objects(kind="interview_validator_schedule", candidate_id=validators[0]).get()
            recipients, subject, html = ValidatorScheduleOutbox.prepare(job, datetime.utcnow())
            self.assertEqual(["referential-validator-1@example.com"], recipients)
            self.assertIn("planning", subject)
            self.assertIn(spare, html)
            self.assertIn("03/12/2035 09h00", html)
            self.assertIn("03/12/2035 09h40", html)
            pending = self.get("referentials/dev-data?group=unassigned").json["data"]["candidates"][0]["id"]
            revision = self.get("referentials/dev-data").json["data"]["revision"]
            moved = action("reassign", revision=revision, candidate_id=sent.candidate_id, validator_id=validators[1])
            self.assertEqual(409, moved.status_code, moved.json)
            overlap = action("reassign", revision=revision, candidate_id=pending, validator_id=validators[0], at="2035-12-03T09:10")
            self.assertEqual(409, overlap.status_code, overlap.json)
            manual = action("reassign", revision=revision, candidate_id=pending, validator_id=validators[0], at="2035-12-03T10:30")
            self.assertEqual(200, manual.status_code, manual.json)
            evaluation = InterviewEvaluation.objects(candidature_id=pending, scheduled_at__ne=None).get()
            self.assertEqual((datetime(2035, 12, 3, 10, 30), 20), (evaluation.scheduled_at, evaluation.scheduled_minutes))
            automatic = action("reassign", revision=revision + 1, candidate_id=pending, validator_id=validators[1])
            self.assertEqual(200, automatic.status_code, automatic.json)
            self.assertEqual("2035-12-04T09:00", automatic.json["data"]["at"])
            self.assertEqual(evaluation.reload().slot_id, InterviewSlot.objects(assigned_validator_ids=validators[1]).get().id.__str__())
            self.assertEqual(200, action("reassign", revision=revision + 2, candidate_id=pending, validator_id=None).status_code)
            self.assertEqual(0, InterviewEvaluation.objects(candidature_id=pending).count())
            self.assertEqual([None], [row["validator"] for row in self.get("referentials/dev-data?group=unassigned").json["data"]["candidates"]])

            # A candidate already invited can be moved once the admin confirms a new invitation.
            revision = self.get("referentials/dev-data").json["data"]["revision"]
            sent_evaluation = InterviewEvaluation.objects(candidature_id=sent.candidate_id).get()
            other = sent_evaluation.validator_id  # same validator, new time: the validator counts checked below stay unchanged
            self.assertEqual(409, action("reassign", revision=revision, candidate_id=sent.candidate_id, validator_id=None).status_code)
            moved = action("reassign", revision=revision, candidate_id=sent.candidate_id, validator_id=other,
                           at="2035-12-05T11:00", reconvene=True)
            self.assertEqual(200, moved.status_code, moved.json)
            self.assertTrue(moved.json["data"]["reconvened"])
            self.assertEqual((other, datetime(2035, 12, 5, 11)), (sent_evaluation.reload().validator_id, sent_evaluation.scheduled_at))
            update = EmailJob.objects(kind="interview_invitation", candidate_id=sent.candidate_id, status="pending").get()
            self.assertTrue(update.payload["updated"])
            recipients, subject, message = InterviewInvitationOutbox.prepare(update, datetime.utcnow())
            self.assertIn("Modification", subject)
            self.assertIn("05/12/2035 à 11h00", message)
            self.assertIn("ne plus tenir compte", message)
            # An invitation queued before a move is never sent with its outdated time.
            waiting = EmailJob.objects(kind="interview_invitation", status="pending", candidate_id__ne=sent.candidate_id).first()
            if waiting:
                waiting_evaluation = InterviewEvaluation.objects(candidature_id=waiting.candidate_id).get()
                InterviewEvaluation.objects(id=waiting_evaluation.id).update_one(set__scheduled_at=datetime(2035, 12, 6, 9))
                self.assertIsNone(InterviewInvitationOutbox.prepare(waiting, datetime.utcnow()))
                InterviewEvaluation.objects(id=waiting_evaluation.id).update_one(set__scheduled_at=waiting_evaluation.scheduled_at)

            now = datetime.utcnow()
            newer = CandidatureCampaign(
                title="Nouvelle promotion", formation="all", status="published",
                start_at=now + timedelta(days=1), end_at=now + timedelta(days=20),
            ).save()
            self.addCleanup(newer.delete)
            self.assertEqual(str(source.id), self.get("referentials/dev-data").json["data"]["candidature_campaign"]["id"])
            newer.update(set__start_at=now - timedelta(days=1))
            fresh = self.get("referentials/dev-data").json["data"]
            self.assertEqual(str(newer.id), fresh["candidature_campaign"]["id"])
            self.assertEqual((0, 0, ""), (fresh["eligible"], fresh["assigned"], fresh["workspace_id"]))
            self.assertEqual(200, action("links", revision=0, campaign_id=str(newer.id), links=[links[0]]).status_code)
            fresh = self.get("referentials/dev-data").json["data"]
            previous = self.get(f"referentials/dev-data?campaign_id={source.id}")
            self.assertEqual(400, previous.status_code)
            self.assertTrue(InterviewCampaign.objects(id=self.campaign.id).first())
            self.assertEqual(3, InterviewEvaluation.objects(campaign_id=str(self.campaign.id)).count())
            newer.update(set__start_at=now - timedelta(days=2), set__end_at=now - timedelta(days=1))
            self.assertEqual(str(newer.id), self.get("referentials/dev-data").json["data"]["candidature_campaign"]["id"])

            rows = [
                {"first_name": "Nouveau", "last_name": "Validateur", "email": "Nouveau.Validateur@example.com"},
                {"first_name": "Membre", "last_name": "3", "email": "referential-validator-3@example.com"},
                {"first_name": "Membre", "last_name": "1", "email": "referential-validator-1@example.com"},
                {"first_name": "Membre", "last_name": "4", "email": "referential-validator-4@example.com"},
                {"first_name": "Doublon", "last_name": "X", "email": "nouveau.validateur@example.com"},
                {"first_name": "Sans", "last_name": "Mail", "email": "pas-un-email"},
            ]
            import_path = "/api/admin/interview-members/import"
            preview = self.client.post(import_path, headers=self.headers, json={"formation": "dev-data", "rows": rows})
            self.assertEqual(200, preview.status_code, preview.json)
            self.assertEqual(["create", "attach", "unchanged", "attach", "error", "error"], [row["action"] for row in preview.json["data"]["rows"]])
            self.assertFalse(User.objects(email="nouveau.validateur@example.com").first())
            with patch("app.routes.admin_routes._send_member_credentials", return_value={"sent": False}):
                imported = self.client.post(import_path, headers=self.headers, json={"formation": "dev-data", "rows": rows, "preview": False})
            self.assertEqual(200, imported.status_code, imported.json)
            created = User.objects(email="nouveau.validateur@example.com").get()
            self.assertEqual(("validator", ["dev-data"]), (created.profile_data["interview_role"], created.profile_data["interview_formations"]))
            self.assertIn("e-mail d’identifiants", imported.json["data"]["rows"][0]["message"])
            self.assertEqual(["dev-web-mobile", "dev-data"], User.objects(id=ids[2]).get().profile_data["interview_formations"])
            coach = User.objects(id=ids[3]).get().profile_data
            self.assertEqual(("coach", ["coach", "validator"]), (coach["interview_role"], coach["interview_roles"]))
            self.assertIn(ids[3], {row["id"] for row in self.get("referentials/dev-data").json["data"]["available_validators"]})
            members = self.client.get("/api/admin/interview-members?role=validator", headers=self.headers).json["data"]
            self.assertEqual(["coach", "validator"], next(row["roles"] for row in members if row["id"] == ids[3]))
            self.assertEqual(400, self.client.post(import_path, headers=self.headers, json={"formation": "inconnu", "rows": rows}).status_code)
            mixed = [
                {"first_name": "Nouveau", "last_name": "Coach", "email": "nouveau.coach@example.com", "role": "Coach"},
                {"first_name": "Double", "last_name": "Rôle", "email": "double@example.com", "role": "validateur et coach"},
                {"first_name": "Sans", "last_name": "Rôle", "email": "defaut@example.com"},
                {"first_name": "Rôle", "last_name": "Faux", "email": "faux@example.com", "role": "directeur"},
            ]
            with patch("app.routes.admin_routes._send_member_credentials", return_value={"sent": True}):
                imported = self.client.post(import_path, headers=self.headers, json={
                    "formation": "dev-data", "rows": mixed, "preview": False, "default_role": "coach",
                }).json["data"]["rows"]
            self.assertEqual(["create", "create", "create", "error"], [row["action"] for row in imported])
            profiles = {email: User.objects(email=email).get().profile_data for email in ("nouveau.coach@example.com", "double@example.com", "defaut@example.com")}
            self.assertEqual(["coach"], profiles["nouveau.coach@example.com"]["interview_roles"])
            self.assertEqual(["validator", "coach"], profiles["double@example.com"]["interview_roles"])
            self.assertEqual("coach", profiles["defaut@example.com"]["interview_role"])

        with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=User.objects(id=validators[0]).get()):
            scoped_data = self.get("bootstrap").json["data"]
            evaluations = self.get(f"evaluations?campaignId={state['workspace_id']}").json["data"]
            listing = self.get(f"evaluations?campaignId={state['workspace_id']}&directSummary=1&sort=schedule&pageSize=1").json
            planned_only = self.get(f"evaluations?campaignId={state['workspace_id']}&directStatus=planned").json
        direct = listing["summary"]["direct"]
        self.assertEqual(2, direct["planned"] + direct["convened"])
        self.assertEqual((0, 0, 0), (direct["draft"], direct["validated"], direct["absent"]))
        self.assertEqual((1, 2), (len(listing["data"]), listing["pagination"]["total"]))
        earliest = min(row.scheduled_at for row in InterviewEvaluation.objects(validator_id=validators[0], scheduled_at__ne=None))
        self.assertEqual(earliest.isoformat(), listing["data"][0]["scheduled_at"])
        self.assertEqual(direct["planned"], planned_only["pagination"]["total"])
        self.assertEqual(direct["convened"] == 1 and listing["data"][0]["candidature_id"] == sent.candidate_id,
                         listing["data"][0]["invitation_sent"])
        self.assertEqual(1, len(scoped_data["slots"]))
        visible_slot = scoped_data["slots"][0]
        self.assertTrue(visible_slot["teams_url"] in links)
        self.assertEqual(2, len(evaluations))
        self.assertEqual({visible_slot["id"]}, {row["slot_id"] for row in evaluations})

    def test_common_period_and_custom_repetition_add_only_available_hours(self):
        now = datetime.utcnow()
        friday = (now + timedelta(days=(4 - now.weekday()) % 7 + 7)).date()
        saturday, sunday, monday = (friday + timedelta(days=offset) for offset in (1, 2, 3))
        source = CandidatureCampaign(title="Calendrier commun", formation="dev-data", status="published",
                                     start_at=now - timedelta(days=1), end_at=now + timedelta(days=20)).save()
        self.addCleanup(source.delete)
        admin = User(email="period-admin@example.com", is_admin=True, admin_type="super_admin",
                     profile_type="student", password_hash="fixture").save()
        members = [User(email=f"period-member-{index}@example.com", is_admin=True, admin_type="competences",
                        profile_type="student", password_hash="fixture",
                        profile_data={"admin_scope": "interview_member", "interview_role": "validator",
                                      "interview_formations": ["dev-data"]}).save() for index in (1, 2)]
        for actor in [admin, *members]:
            self.addCleanup(actor.delete)
        first, second = members
        first_id, second_id = str(first.id), str(second.id)
        endpoint = "/api/admin/interviews/referentials/dev-data"
        availability = endpoint + "/availability"
        mine = "/api/admin/interviews/my-availability"

        def post(path, values, actor=admin, status=200):
            with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=actor):
                response = self.client.post(path, headers=self.headers, json={"campaign_id": str(source.id), **values})
            self.assertEqual(status, response.status_code, response.get_data(as_text=True))
            return response.json.get("data")

        period = {
            "start_date": friday.isoformat(), "end_date": monday.isoformat(), "weekdays": [0, 4, 5],
            "ranges": [{"start": "08:00", "end": "10:00"}, {"start": "14:00", "end": "17:00"}],
        }
        post(endpoint, {"action": "links", "revision": 0, "links": [
            {"email": first.email, "url": "https://meet.google.com/abc-defg-hij"},
            {"email": second.email, "url": "https://teams.microsoft.com/l/meetup-join/period-test"},
        ]})
        with patch("app.routes.interview_routes.availability_service.now", return_value=now):
            setup = {"operation": "set_period", "revision": 1, "period": period}
            post(availability, {**setup, "period": {**period, "weekdays": []}}, status=400)
            post(mine, {**setup, "formation": "dev-data"}, first, status=403)
            common = post(availability, setup)
            self.assertEqual((period, {first_id: [], second_id: []}), (common["period"], common["validators"]))

            initial = post(mine, {"operation": "add", "formation": "dev-data", "revision": common["revision"],
                                  "start": f"{friday}T08:30", "end": f"{friday}T09:00"}, first)
            original = initial["validators"][first_id][0]
            applied = post(mine, {"operation": "use_period", "formation": "dev-data", "revision": initial["revision"]}, first)
            windows = applied["validators"][first_id]
            self.assertEqual((7, {first_id}), (applied["added"], set(applied["validators"])))
            self.assertEqual({friday.isoformat(), saturday.isoformat(), monday.isoformat()},
                             {window["start"][:10] for window in windows})
            self.assertIn(original, windows)
            self.assertEqual([("08:00", "08:30"), ("08:30", "09:00"), ("09:00", "10:00"), ("14:00", "17:00")],
                             [(window["start"][11:], window["end"][11:]) for window in windows
                              if window["start"].startswith(friday.isoformat())])
            repeated = post(mine, {"operation": "use_period", "formation": "dev-data", "revision": applied["revision"]}, first)
            self.assertEqual((0, applied["revision"], windows),
                             (repeated["added"], repeated["revision"], repeated["validators"][first_id]))

            custom = post(mine, {"operation": "add_period", "formation": "dev-data", "revision": repeated["revision"],
                                 "period": {**period, "weekday_ranges": [
                                     {"weekday": 0, "ranges": [{"start": "10:00", "end": "14:00"}]},
                                     {"weekday": 4, "ranges": [{"start": "08:00", "end": "11:00"}]},
                                 ]}}, second)
            self.assertEqual([f"{friday}T08:00", f"{monday}T10:00"],
                             [window["start"] for window in custom["validators"][second_id]])
            self.assertEqual([f"{friday}T11:00", f"{monday}T14:00"],
                             [window["end"] for window in custom["validators"][second_id]])
            workspace = InterviewCampaign.objects(candidature_campaign_id=str(source.id)).get()
            InterviewEvaluation(
                campaign_id=str(workspace.id), candidature_id=str(ObjectId()), validator_id=second_id,
                scheduled_at=datetime.fromisoformat(f"{friday}T08:30"), scheduled_minutes=15,
            ).save()
            tuesday = monday + timedelta(days=1)
            replacement_request = {
                "operation": "replace_period", "formation": "dev-data", "revision": custom["revision"],
                "period": {**period, "end_date": tuesday.isoformat(), "weekday_ranges": [
                    {"weekday": 0, "ranges": [{"start": "11:00", "end": "12:00"}]},
                    {"weekday": 1, "ranges": [{"start": "08:00", "end": "11:00"}]},
                ]},
            }
            replaced = post(mine, replacement_request, second)
            self.assertEqual((1, 2), (replaced["removed"], replaced["added"]))
            self.assertEqual([(f"{friday}T08:00", f"{friday}T11:00", 1),
                              (f"{monday}T11:00", f"{monday}T12:00", 0),
                              (f"{tuesday}T08:00", f"{tuesday}T11:00", 0)],
                             [(window["start"], window["end"], window["booked"])
                              for window in replaced["validators"][second_id]])
            retried = post(mine, {**replacement_request, "revision": replaced["revision"]}, second)
            self.assertEqual((0, 0, replaced["revision"]), (retried["removed"], retried["added"], retried["revision"]))
            saturday_window = next(window for window in windows if window["start"] == f"{saturday}T08:00")
            removed = post(availability, {"operation": "remove", "validator_id": first_id,
                                          "revision": replaced["revision"], "window_id": saturday_window["id"]})
            self.assertEqual({first_id, second_id}, set(removed["validators"]))
            self.assertEqual([window for window in windows if window["id"] != saturday_window["id"]],
                             removed["validators"][first_id])
            self.assertFalse(any(window["start"].startswith(sunday.isoformat())
                                 for rows in removed["validators"].values() for window in rows))

    def test_confirmed_availability_and_replacement_keep_candidate_link_current(self):
        now = datetime.utcnow()
        friday = (now + timedelta(days=(4 - now.weekday()) % 7 + 7)).replace(hour=9, minute=0, second=0, microsecond=0)
        saturday = friday + timedelta(days=1, hours=5)
        source = CandidatureCampaign(title="Simulation disponibilité", formation="dev-data", status="published",
                                     start_at=now - timedelta(days=1), end_at=now + timedelta(days=20)).save()
        self.addCleanup(source.delete)
        admin = User(email="planning-test@example.com", first_name="Awa", is_admin=True, admin_type="super_admin",
                     profile_type="student", password_hash="test-fixture").save()
        members = [User(email=f"availability-{index}@example.com", first_name=f"Validateur {index}",
                        is_admin=True, admin_type="competences", profile_type="student", password_hash="test-fixture",
                        profile_data={"admin_scope": "interview_member", "interview_role": "validator",
                                      "interview_formations": ["dev-data"]}).save() for index in (1, 2)]
        for user in [admin, *members]:
            self.addCleanup(user.delete)
        self.addCleanup(Candidature.objects(candidature_campaign_id=str(source.id)).delete)
        first, back_up = members
        members_ids = [str(user.id) for user in members]
        for index in range(4):
            Candidature(first_name=f"Simulation {index}", last_name="Diop", email=f"simulation{index}@example.com",
                        phone="+221771234567", date_of_birth=(now - timedelta(days=23 * 365)).date(),
                        place_of_birth="Dakar", gender="male", cni_or_passport_number=f"avail-{index}",
                        nationality="Sénégal", region_of_residence="Dakar", training_site="dakar", desired_training="dev-data",
                        computer_skills=True, available_for_10_months=True, accept_conditions=True,
                        candidature_campaign_id=str(source.id), created_at=now).save()
        self.client.application.config.update(SECRET_KEY="isolated-interview-test", FRONTEND_URL="https://odc.example.test")
        endpoint = "/api/admin/interviews/referentials/dev-data"
        public = "/api/interviews/appointment"
        mine = "/api/admin/interviews/my-availability"
        simulated_now = now

        def post(path, values, actor=admin, status=200):
            with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=actor):
                response = self.client.post(path, headers=self.headers, json={**values, "campaign_id": str(source.id)})
            self.assertEqual(status, response.status_code, response.get_data(as_text=True))
            return response.json.get("data")

        def at(value):
            return value.isoformat(timespec="minutes")

        def add(actor, revision, start, end):
            return post(mine, {"formation": "dev-data", "operation": "add", "revision": revision,
                               "start": at(start), "end": at(end)}, actor)

        def view(token, status=200):
            with patch("app.routes.interview_routes.datetime") as clock:
                clock.utcnow.return_value = simulated_now
                result = self.client.post(public, json={"token": token})
            self.assertEqual(status, result.status_code, result.get_data(as_text=True))
            self.assertEqual("no-store", result.headers["Cache-Control"])
            return result.json.get("data")

        teams = "https://teams.microsoft.com/l/meetup-join/interview-example"
        meet = "https://meet.google.com/abc-defg-hij"
        transport = Mock(is_configured=True)
        transport.send_html.return_value = {"sent": True}

        def drain():
            outbox = InterviewInvitationOutbox(transport=transport, now=lambda: simulated_now)
            with self.client.application.app_context():
                for _ in range(20):
                    if not outbox.run_once():
                        return
            self.fail("The mail queue did not drain")

        with (patch("app.routes.interview_routes.availability_service.now", side_effect=lambda: simulated_now),
              patch("app.services.email_outbox.EmailTransport", return_value=transport)):
            post(endpoint, {"action": "links", "revision": 0, "links": [
                {"email": first.email, "url": teams}, {"email": back_up.email, "url": meet},
            ]})
            workspace_id = str(InterviewCampaign.objects(candidature_campaign_id=str(source.id)).get().id)
            self.addCleanup(EmailJob.objects(batch_key=workspace_id).delete)
            slot = add(first, 1, friday, friday + timedelta(minutes=45))["validators"][str(first.id)][0]
            schedule = {"start_date": "", "day_start": "09:00", "day_end": "17:00",
                        "duration": 15, "breaks": [], "skip_sunday": True}
            dispatch = {"action": "dispatch", "revision": 2, "per_validator": 10, "validator_id": str(first.id),
                        "schedule": schedule, "require_availability": True}
            later_preview = post(endpoint, {
                **dispatch, "preview": True, "schedule": {**schedule, "start_date": saturday.date().isoformat()},
            })
            self.assertEqual((0, 4), (later_preview["new_assignments"], later_preview["unassigned"]))
            preview = post(endpoint, {**dispatch, "preview": True})
            self.assertEqual((3, 1), (preview["new_assignments"], preview["unassigned"]))
            post(endpoint, {**dispatch, "seed": preview["seed"], "plan": preview["plan"]})
            rows = list(InterviewEvaluation.objects(validator_id=str(first.id)).order_by("scheduled_at"))
            self.assertEqual([friday + timedelta(minutes=15 * index) for index in range(3)], [row.scheduled_at for row in rows])
            post(endpoint, {"action": "notify", "confirmed": True, "require_availability": True, "revision": 3})
            simulated_now = datetime.utcnow() + timedelta(seconds=1)
            drain()
            self.assertEqual(3, transport.send_html.call_count)
            tokens = {call.args[0][0]: re.search(r"/entretiens/rendez-vous#([\w.-]+)", call.args[2])[1]
                      for call in transport.send_html.call_args_list}
            emails = [Candidature.objects(id=row.candidature_id).get().email for row in rows]
            self.assertEqual("scheduled", view(tokens[emails[0]])["status"])
            view("incorrect-signature", 404)
            first_backup_window = add(back_up, 3, friday, friday + timedelta(minutes=15))["validators"][str(back_up.id)][0]
            add(back_up, 4, saturday, saturday + timedelta(minutes=15))

            simulated_now = friday - timedelta(minutes=5)
            self.assertEqual("ready", view(tokens[emails[0]])["status"])
            self.assertEqual(teams, view(tokens[emails[0]])["meeting_url"])
            alerts = InterviewPresenceAlerts(transport=transport, now=lambda: simulated_now)
            alerts.enqueue()
            alerts.enqueue()
            self.assertEqual(1, EmailJob.objects(kind=PRESENCE_ALERT_KIND, candidate_id=str(admin.id)).count())
            drain()
            self.assertEqual([admin.email], transport.send_html.call_args.args[0])
            transport.send_html.reset_mock()

            absence = {"operation": "absence", "revision": 5, "validator_id": members_ids[0], "window_id": slot["id"]}
            post(mine, {"formation": "dev-data", "operation": "ready", "revision": 5,
                        "window_id": slot["id"]}, back_up, status=400)
            replacement = post(endpoint + "/availability", {**absence, "preview": True})
            self.assertEqual((1, 1, 1), (replacement["same_time"], replacement["moved"], replacement["postponed"]))
            post(endpoint + "/availability", {**absence, "plan": replacement["plan"]})
            self.assertEqual("ready", view(tokens[emails[0]])["status"])
            self.assertEqual(meet, view(tokens[emails[0]])["meeting_url"])
            self.assertEqual(at(saturday) + "Z", view(tokens[emails[1]])["starts_at"])
            self.assertEqual("postponed", view(tokens[emails[2]])["status"])
            self.assertIsNone(rows[2].reload().validator_id)
            self.assertEqual(str(back_up.id), rows[0].reload().validator_id)
            post(mine, {"formation": "dev-data", "operation": "ready", "revision": 6,
                        "window_id": first_backup_window["id"]}, back_up)
            self.assertEqual(meet, view(tokens[emails[0]])["meeting_url"])
            report_job = EmailJob.objects(batch_key=workspace_id, candidate_id=rows[2].candidature_id, status="pending").get()
            report_job.update(set__status="failed")
            post(endpoint, {"action": "notify", "confirmed": True, "retry": True, "revision": 7})
            self.assertEqual("pending", report_job.reload().status)
            drain()
            self.assertEqual(3, transport.send_html.call_count)
            self.assertTrue(any("Report de votre entretien" in call.args[1] for call in transport.send_html.call_args_list))
            for call in transport.send_html.call_args_list:
                self.assertIn(tokens[call.args[0][0]], call.args[2])
            transport.send_html.reset_mock()
            new_time = saturday + timedelta(hours=1)
            add(back_up, 7, new_time, new_time + timedelta(minutes=15))
            post(endpoint, {"action": "reassign", "revision": 8, "candidate_id": rows[2].candidature_id,
                            "validator_id": str(back_up.id), "at": at(new_time), "reconvene": True})
            self.assertEqual(at(new_time) + "Z", view(tokens[emails[2]])["starts_at"])
            drain()
            self.assertEqual(1, transport.send_html.call_count)
            self.assertIn(tokens[emails[2]], transport.send_html.call_args.args[2])

    def test_questionnaire_routes_preserve_questions_and_lock_weighted_score(self):
        self.campaign.update(set__candidature_campaign_id=str(ObjectId()))
        self.slots["current"].update(set__assigned_validator_ids=[str(self.admin.id)])
        evaluation = self.records["current"]
        admin = SimpleNamespace(id=ObjectId(), admin_type="super_admin", is_admin=True, is_active=True, profile_data={})
        bank_path = "/api/admin/interviews/campaigns/" + str(self.campaign.id) + "/question-bank"
        evaluation_path = "/api/admin/interviews/evaluations/" + str(evaluation.id) + "/questionnaire"
        rows = []
        for section, profiles, number in (
            ("technique", ("avec", "sans"), 5), ("motivation", ("tous",), 3), ("social", ("tous",), 2),
        ):
            for profile in profiles:
                for topic in range(number):
                    rows.append({
                        "section": section, "profile": profile, "topic": f"Thème {topic}", "points": 2,
                        "prompt": f"Question {section} {profile} {topic}",
                        "options": ["Oui", "Non", "Peut-être"] if section == "technique" else [],
                        "correct": "A" if section == "technique" else "",
                    })

        self.assertEqual(403, self.client.get(bank_path, headers=self.headers).status_code)
        with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=admin):
            response = self.client.put(bank_path, headers=self.headers, json={"questions": rows, "revision": 0})
            self.assertEqual(200, response.status_code, response.json)
            self.assertEqual(1, response.json["data"]["revision"])
            stale = self.client.put(bank_path, headers=self.headers, json={"questions": rows, "revision": 0})
            self.assertEqual(409, stale.status_code)
        response = self.client.post(evaluation_path, headers=self.headers, json={"profile": "sans"})
        self.assertEqual(200, response.status_code, response.json)
        form = response.json["data"]
        self.assertEqual(10, len(form["questions"]))
        self.assertTrue(all("correct" not in question for question in form["questions"]))
        self.assertEqual("sans", form["profile"])
        with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=admin):
            added = {**rows[5], "prompt": "Variante technique"}
            response = self.client.patch(bank_path, headers=self.headers, json={"action": "add", "question": added, "revision": 1})
            self.assertEqual(200, response.status_code, response.json)
            response = self.client.patch(bank_path, headers=self.headers, json={
                "action": "edit", "index": len(rows), "question": {**added, "points": 3}, "revision": 2,
            })
            self.assertEqual(3, response.json["data"]["questions"][-1]["points"])
            toggle = {"action": "set_active", "index": 5, "active": False}
            self.assertEqual(409, self.client.patch(bank_path, headers=self.headers, json={**toggle, "revision": 2}).status_code)
            response = self.client.patch(bank_path, headers=self.headers, json={**toggle, "revision": 3})
            stored = response.json["data"]["questions"]
            self.assertIs(stored[5]["active"], False)
            self.assertIn(added["prompt"], {question["prompt"] for question in generate_questions(stored, "sans")})
            response = self.client.put(bank_path, headers=self.headers, json={
                "questions": [{**rows[-1], "prompt": "Variante sociale"}], "mode": "append", "revision": 4,
            })
            self.assertEqual(len(rows) + 2, len(response.json["data"]["questions"]))
            self.assertIs(response.json["data"]["questions"][5]["active"], False)
            response = self.client.patch(bank_path, headers=self.headers, json={**toggle, "active": True, "revision": 5})
            self.assertTrue(response.json["data"]["questions"][5].get("active", True))
            config_path = bank_path.replace("question-bank", "questionnaire-config")
            invalid = {"technique": {"count": 5, "weight": 60}, "motivation": {"count": 3, "weight": 20}, "social": {"count": 2, "weight": 19}}
            self.assertEqual(400, self.client.put(config_path, headers=self.headers, json={"config": invalid}).status_code)
            larger = {**invalid, "social": {"count": 4, "weight": 20}}
            response = self.client.put(config_path, headers=self.headers, json={"config": larger})
            self.assertEqual(200, response.status_code, response.json)
            self.assertEqual(larger, response.json["data"]["config"])
            self.assertIn("au moins 4", response.json["data"]["coverage_error"])
            response = self.client.put(config_path, headers=self.headers, json={"config": {**larger, "social": {"count": 2, "weight": 20}}})
            self.assertIsNone(response.json["data"]["coverage_error"])
            replacement = [{**row, "prompt": "Nouveau " + row["prompt"]} for row in rows]
            response = self.client.put(bank_path, headers=self.headers, json={"questions": replacement, "revision": 6})
            self.assertEqual(200, response.status_code, response.json)
            self.assertEqual(3, response.json["data"]["questionnaires_reset"])

        regenerated = self.client.post(evaluation_path, headers=self.headers, json={"profile": "avec"})
        self.assertNotEqual(form["questions"], regenerated.json["data"]["questions"])
        self.assertTrue(all(question["prompt"].startswith("Nouveau ") for question in regenerated.json["data"]["questions"]))
        self.assertEqual(60, regenerated.json["data"]["config"]["technique"]["weight"])
        check = self.client.post(evaluation_path + "/check", headers=self.headers, json={
            "question_id": "1", "answer": "B", "revision": 1,
        })
        self.assertEqual(200, check.status_code, check.json)
        self.assertEqual({"outcome": "incorrect", "expected_option": "A", "points": 0, "answer": "B"}, check.json["data"])
        outside = evaluation_path.replace(str(evaluation.id), str(self.records["past"].id)) + "/check"
        self.assertEqual(403, self.client.post(outside, headers=self.headers, json={}).status_code)
        self.assertEqual({}, evaluation.reload().questionnaire["answers"])
        answers = {
            question["id"]: "A" if question["section"] == "technique" else {"points": 1}
            for question in form["questions"]
        }
        draft_answers = {"1": "A", "2": "B", "3": "aucune", "6": {"points": 0, "comment": "Réponse à approfondir"}}
        session = str(uuid4())
        draft_data = {"action": "draft", "revision": 1, "answers": draft_answers, "draft_session": session, "draft_sequence": 2}
        draft = self.client.patch(evaluation_path, headers=self.headers, json=draft_data)
        self.assertEqual(200, draft.status_code, draft.json)
        self.assertEqual(2, draft.json["data"]["revision"])
        out_of_order = self.client.patch(evaluation_path, headers=self.headers, json={**draft_data, "draft_sequence": 1, "answers": {}})
        self.assertEqual(200, out_of_order.status_code)
        self.assertEqual(draft_answers, out_of_order.json["data"]["answers"])
        self.assertEqual(2, out_of_order.json["data"]["revision"])
        other_session = self.client.patch(evaluation_path, headers=self.headers, json={**draft_data, "draft_session": str(uuid4())})
        self.assertEqual(409, other_session.status_code)
        close_save = self.client.patch(evaluation_path, headers=self.headers, json={**draft_data, "draft_sequence": 3, "comment": "À reprendre"})
        self.assertEqual(200, close_save.status_code)
        self.assertEqual(3, close_save.json["data"]["revision"])
        self.assertEqual("À reprendre", close_save.json["data"]["comment"])
        validator_view = self.client.get(evaluation_path, headers=self.headers).json["data"]
        self.assertNotIn("review", validator_view)
        self.assertEqual({"1", "2", "3"}, set(validator_view["feedback"]))
        with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=admin):
            response = self.client.get(evaluation_path, headers=self.headers)
        self.assertEqual(200, response.status_code, response.json)
        details = response.json["data"]
        self.assertEqual("avec", details["profile"])
        self.assertEqual(draft_answers, details["answers"])
        self.assertTrue(details["review"]["saved_at"])
        marks = details["review"]["questions"]
        self.assertEqual({"outcome": "correct", "expected_option": "A", "points": 2}, marks["1"])
        self.assertEqual({"outcome": "incorrect", "expected_option": "A", "points": 0}, marks["2"])
        self.assertEqual("no_answer", marks["3"]["outcome"])
        self.assertEqual({"outcome": "unanswered", "expected_option": "A", "points": None}, marks["4"])
        self.assertEqual({"outcome": "graded", "points": 0}, marks["6"])
        self.assertIsNone(details["scores"])
        submit = {"action": "validate", "revision": 3, "answers": answers}
        validated = self.client.patch(evaluation_path, headers=self.headers, json=submit)
        self.assertEqual(200, validated.status_code, validated.json)
        # Replacing the bank regenerated this questionnaire with the current 60/20/20 configuration.
        self.assertEqual({"technique": 60, "motivation": 10, "social": 10, "global": 80}, validated.json["data"]["scores"])
        self.assertTrue(evaluation.reload().is_locked)
        self.assertEqual(409, self.client.patch(evaluation_path, headers=self.headers, json={**submit, "revision": 4}).status_code)
        self.assertEqual(409, self.client.patch(evaluation_path, headers=self.headers, json={**draft_data, "draft_sequence": 4}).status_code)
        self.assertEqual(403, self.client.get(evaluation_path.replace(str(evaluation.id), str(self.records["past"].id)), headers=self.headers).status_code)
        with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=admin):
            reopened = self.client.patch(evaluation_path, headers=self.headers, json={"action": "reopen", "revision": 4})
        self.assertEqual(200, reopened.status_code, reopened.json)
        self.assertEqual("draft", reopened.json["data"]["status"])
        self.assertFalse(evaluation.reload().is_locked)
        self.assertFalse(self.client.get(evaluation_path, headers=self.headers).json["data"]["read_only"])

        archived = CandidatureCampaign(
            title="Promotion archivée", formation="all", status="archived",
            start_at=datetime(2026, 1, 1), end_at=datetime(2026, 2, 1),
        ).save()
        self.campaign.update(set__candidature_campaign_id=str(archived.id))
        revision = reopened.json["data"]["revision"]
        self.assertTrue(self.client.get(evaluation_path, headers=self.headers).json["data"]["read_only"])
        blocked = self.client.patch(evaluation_path, headers=self.headers, json={"action": "draft", "revision": revision, "answers": {}})
        self.assertEqual(403, blocked.status_code, blocked.json)
        self.assertEqual(403, self.client.post(evaluation_path + "/check", headers=self.headers, json={
            "question_id": "1", "answer": "A", "revision": revision,
        }).status_code)
        with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=admin):
            self.assertFalse(self.client.get(evaluation_path, headers=self.headers).json["data"]["read_only"])
            corrected = self.client.patch(evaluation_path, headers=self.headers, json={"action": "validate", "revision": revision, "answers": answers})
        self.assertEqual(200, corrected.status_code, corrected.json)
        self.assertEqual("validated", corrected.json["data"]["status"])
        self.assertEqual(str(admin.id), evaluation.reload().questionnaire["finalized_by"])

    def test_bootstrap_slots_and_evaluations_hide_past_and_future(self):
        bootstrap = self.get("bootstrap")
        self.assertEqual(200, bootstrap.status_code)
        data = bootstrap.json["data"]
        self.assertEqual(["current"], [slot["label"] for slot in data["slots"]])
        self.assertEqual(["filter"], data["slots"][0]["access"]["editable_roles"])
        self.assertTrue(data["server_now"].endswith("Z"))
        self.assertEqual(["current"], [slot["label"] for slot in self.get("slots").json["data"]])
        page = self.get("evaluations?pageSize=25")
        self.assertEqual([str(self.records["current"].id)], [item["id"] for item in page.json["data"]])

    def test_direct_slot_filter_and_csv_cannot_bypass_window(self):
        response = self.get("evaluations?slotId=" + str(self.slots["future"].id))
        self.assertEqual([], response.json["data"])
        csv = self.get("evaluations/export").get_data(as_text=True)
        self.assertIn("current@example.com", csv)
        self.assertNotIn("past@example.com", csv)
        self.assertNotIn("future@example.com", csv)

    def test_filter_patch_after_end_is_403_without_persisting(self):
        self.now = self.slots["current"].end_at
        response = self.client.patch(
            "/api/admin/interviews/evaluations/" + str(self.records["current"].id),
            headers=self.headers, json={"filter_review": {}},
        )
        self.assertEqual(403, response.status_code)
        self.assertEqual({}, self.records["current"].reload().filter_review)
        self.assertNotIn("current", [slot["label"] for slot in self.get("slots").json["data"]])

    def test_validator_can_read_and_save_own_section_after_end(self):
        slot = self.slots["past"]
        slot.assigned_validator_ids = [str(self.admin.id)]
        slot.save()
        response = self.client.patch(
            "/api/admin/interviews/evaluations/" + str(self.records["past"].id),
            headers=self.headers, json={"validator_review": {}},
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual(str(self.admin.id), self.records["past"].reload().validator_review["_owner_admin_id"])
        slots = self.get("slots").json["data"]
        past = next(item for item in slots if item["label"] == "past")
        self.assertEqual(["validator"], past["access"]["editable_roles"])

    def test_validator_elsewhere_does_not_unlock_filter_slot(self):
        self.slots["past"].assigned_validator_ids = [str(self.admin.id)]
        self.slots["past"].save()
        self.now = self.slots["current"].end_at
        visible_ids = self.query._get_assigned_slot_ids(self.admin)
        self.assertIn(str(self.slots["past"].id), visible_ids)
        self.assertNotIn(str(self.slots["current"].id), visible_ids)

    def test_filter_cannot_save_a_future_slot_even_with_direct_url(self):
        response = self.client.patch(
            "/api/admin/interviews/evaluations/" + str(self.records["future"].id),
            headers=self.headers, json={"filter_review": {}},
        )
        self.assertEqual(403, response.status_code)
        self.assertEqual({}, self.records["future"].reload().filter_review)

    def test_mixed_payload_cannot_write_expired_filter_review(self):
        self.slots["past"].assigned_validator_ids = [str(self.admin.id)]
        self.slots["past"].save()
        response = self.client.patch(
            "/api/admin/interviews/evaluations/" + str(self.records["past"].id),
            headers=self.headers, json={"filter_review": {}, "validator_review": {}},
        )
        self.assertEqual(403, response.status_code)
        evaluation = self.records["past"].reload()
        self.assertEqual({}, evaluation.filter_review)
        self.assertEqual({}, evaluation.validator_review)

    def test_members_cannot_reschedule_slots_or_create_campaigns(self):
        for method, path, data in (
            ("patch", "slots/" + str(self.slots["past"].id), {"end_at": "2030-01-01T12:00"}),
            ("post", "slots", {}), ("post", "campaigns", {}),
            ("patch", "campaigns/" + str(self.campaign.id), {"status": "active"}),
            ("post", "evaluations/seed", {}),
        ):
            with self.subTest(path=path):
                response = getattr(self.client, method)(
                    "/api/admin/interviews/" + path, headers=self.headers, json=data,
                )
                self.assertEqual(403, response.status_code)

    def test_planning_admin_keeps_all_slots(self):
        self.admin.profile_data = {}
        self.assertEqual(3, len(self.get("slots").json["data"]))


if __name__ == "__main__":
    unittest.main()
