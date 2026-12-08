"""Thread-safe candidate access control for online tests."""

from collections import defaultdict
from datetime import datetime, timedelta
import logging
from queue import Full, Queue
import threading
import time

from bson import ObjectId
from bson.errors import InvalidId

from app.models.candidature import Candidature
from app.models.test import Test
from app.models.test_group import TestGroup
from app.models.test_result import TestResult
from app.services.tests.formation_catalog import normalize_formation
from app.utils.shared_rate_limit import shared_rate_limited


logger = logging.getLogger(__name__)


class TestAccessError(Exception):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


class SlidingWindowRateLimiter:
    def __init__(self, limit=5, window=60, max_keys=10000):
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self.attempts = defaultdict(list)
        self.lock = threading.Lock()

    def is_limited(self, key, now=None):
        shared = shared_rate_limited(f"test:{key}", self.limit, self.window, now)
        if shared is not None:
            return shared
        now = now or time.time()
        with self.lock:
            self._cleanup(now)
            recent = [
                attempt
                for attempt in self.attempts[key]
                if now - attempt < self.window
            ]
            self.attempts[key] = recent
            if len(recent) >= self.limit:
                return True
            recent.append(now)
            return False

    def _cleanup(self, now):
        if len(self.attempts) <= self.max_keys:
            return
        stale = [
            key
            for key, attempts in self.attempts.items()
            if not attempts or now - attempts[-1] >= self.window
        ]
        for key in stale:
            self.attempts.pop(key, None)


class ExpiringTestCache:
    def __init__(self, ttl=300):
        self.ttl = ttl
        self.values = {}
        self.loading_locks = defaultdict(threading.Lock)
        self.lock = threading.Lock()

    def get(self, test_id):
        now = time.time()
        key = str(test_id)
        cached = self._read_cached(key, now)
        if cached:
            return cached

        with self.loading_locks[key]:
            now = time.time()
            cached = self._read_cached(key, now)
            if cached:
                return cached

            test = Test.objects(id=test_id).only(
                "id",
                "title",
                "referentiel",
                "scheduledDate",
                "scheduledTime",
                "duration",
                "totalQuestions",
                "status",
                "translations",
            ).first()
            if test:
                with self.lock:
                    self.values[key] = {
                        "value": test,
                        "timestamp": now,
                    }
            return test

    def invalidate(self, test_id):
        with self.lock:
            self.values.pop(str(test_id), None)

    def _read_cached(self, key, now):
        with self.lock:
            self._cleanup(now)
            cached = self.values.get(key)
            if cached and now - cached["timestamp"] < self.ttl:
                return cached["value"]
        return None

    def _cleanup(self, now):
        expired = [
            key
            for key, cached in self.values.items()
            if now - cached["timestamp"] >= self.ttl
        ]
        for key in expired:
            self.values.pop(key, None)


class AsyncAccessLogger:
    def __init__(self, maxsize=5000):
        self.queue = Queue(maxsize=maxsize)
        self.start_lock = threading.Lock()
        self.started = False

    def enqueue(self, payload):
        self._start()
        try:
            self.queue.put_nowait(payload)
        except Full:
            logger.warning(
                "Access log queue full for test_id=%s",
                payload.get("test_id"),
            )

    def _start(self):
        if self.started:
            return
        with self.start_lock:
            if self.started:
                return
            thread = threading.Thread(
                target=self._worker,
                daemon=True,
                name="test-access-log-worker",
            )
            thread.start()
            self.started = True

    def _worker(self):
        while True:
            payload = self.queue.get()
            try:
                self._persist(payload)
            except Exception as error:
                logger.warning(
                    "Access log error test_id=%s error=%s",
                    payload.get("test_id"),
                    error,
                )
            finally:
                self.queue.task_done()

    @staticmethod
    def _persist(payload):
        if payload.get("status") != "success":
            logger.warning(
                "Access denied test_id=%s email=%s ip=%s reason=%s",
                payload.get("test_id"),
                payload.get("email"),
                payload.get("ip"),
                payload.get("reason"),
            )
            return
        test = Test.objects(id=payload.get("test_id")).first()
        if not test:
            return
        Test.objects(id=test.id).update_one(
            inc__totalConnections=1,
            set__updatedAt=datetime.utcnow(),
        )


class TestAccessService:
    def __init__(self, rate_limiter=None, cache=None, access_logger=None):
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter()
        self.cache = cache or ExpiringTestCache()
        self.access_logger = access_logger or AsyncAccessLogger()

    def content_access(self, test_id, email, phone, ip):
        return self._verify_candidate_access(test_id, email, phone, ip, rate_limit_prefix="content")

    def verify(self, test_id, email, phone, ip):
        access = self._verify_candidate_access(
            test_id=test_id,
            email=email,
            phone=phone,
            ip=ip,
            rate_limit_prefix="access",
        )
        self.access_logger.enqueue({
            "status": "success",
            "email": access["candidate"]["email"],
            "test_id": access["test"]["id"],
            "candidate_id": access["candidate"]["id"],
            "ip": ip,
        })
        return access

    def _verify_candidate_access(
        self,
        test_id,
        email,
        phone,
        ip,
        rate_limit_prefix,
        allow_existing_result=False,
        skip_rate_limit=False,
        late_submission_grace_seconds=0,
    ):
        email = (email or "").strip().lower()
        phone = (phone or "").strip()
        if not skip_rate_limit and self.rate_limiter.is_limited(
            f"{rate_limit_prefix}:{ip}:{email or 'unknown'}",
        ):
            raise TestAccessError(
                "⏳ Trop de tentatives, réessayez plus tard",
                429,
            )
        if not email or not phone:
            self._deny(test_id, email, ip, "missing_fields")
            raise TestAccessError("Email et numéro requis", 400)
        try:
            test_object_id = ObjectId(test_id)
        except InvalidId as error:
            self._deny(test_id, email, ip, "invalid_test_id")
            raise TestAccessError(
                "Identifiant de test invalide",
                400,
            ) from error

        # Authorization must use fresh dates even when another API worker
        # changed the test. Only the public metadata endpoint uses the cache.
        test = Test.objects(id=test_object_id).only(
            "id", "title", "referentiel", "scheduledDate", "scheduledTime", "duration", "status",
        ).first()
        if not test:
            self._deny(test_id, email, ip, "test_not_found")
            raise TestAccessError("Test non trouvé", 404)

        candidature = Candidature.objects(email=email).only(
            "id",
            "first_name",
            "last_name",
            "email",
            "phone",
        ).first()
        if not candidature or not candidature.phone:
            self._deny(test_id, email, ip, "email_not_found")
            raise TestAccessError("Email ou numéro incorrect", 403)

        stored_phone = self.normalize_digits(candidature.phone)
        incoming_phone = self.normalize_digits(phone)
        if (
            len(incoming_phone) < 9
            or (stored_phone != incoming_phone
            and not stored_phone.endswith(incoming_phone)
            )
        ):
            self._deny(test_id, email, ip, "phone_mismatch")
            raise TestAccessError("Numéro incorrect", 403)

        existing_result = TestResult.objects(
            testId=str(test.id),
            candidate__email=email,
        ).only("id").first()
        if existing_result and not allow_existing_result:
            self._deny(test_id, email, ip, "already_passed")
            raise TestAccessError("Test déjà passé", 403)

        group = TestGroup.objects(test_id=test_id).only(
            "candidate_ids",
            "formation",
        ).first()
        if not group:
            self._deny(test_id, email, ip, "group_not_found")
            raise TestAccessError("Groupe du test non trouvé", 404)

        candidate_ids = {
            str(candidate_id)
            for candidate_id in group.candidate_ids or []
        }
        if (
            str(candidature.id) not in candidate_ids
            or normalize_formation(group.formation)
            != normalize_formation(test.referentiel)
        ):
            self._deny(test_id, email, ip, "not_in_group")
            raise TestAccessError(
                "Vous ne faites pas partie du groupe autorisé "
                "pour ce test",
                403,
            )

        # A confirmed result may be acknowledged again after the window closes;
        # this never allows a first late attempt or changes the stored answers.
        if not (existing_result and allow_existing_result):
            if test.status == "draft":
                raise TestAccessError("Test non accessible", 403)
            self._validate_time_window(
                test,
                late_submission_grace_seconds=late_submission_grace_seconds,
            )
        return {
            "candidate": {
                "id": str(candidature.id),
                "firstName": candidature.first_name,
                "lastName": candidature.last_name,
                "email": candidature.email,
            },
            "test": {
                "id": str(test.id),
                "title": test.title,
                "referentiel": test.referentiel,
            },
        }

    def get_public_metadata(self, test_id):
        started_at = time.perf_counter()
        test = self.cache.get(test_id)
        if not test:
            raise TestAccessError("Test non trouvé", 404)
        metadata = {
            "id": str(test.id),
            "title": test.title,
            "referentiel": test.referentiel,
            "duration": test.duration,
            "scheduledDate": test.scheduledDate,
            "scheduledTime": test.scheduledTime,
            "totalQuestions": (
                test.totalQuestions or len(test.questions or [])
            ),
            "status": test.status,
        }
        english = (getattr(test, "translations", None) or {}).get("en") or {}
        if isinstance(english.get("title"), str) and english["title"]:
            metadata["translations"] = {"en": {"title": english["title"]}}
        logger.info(
            "Public test metadata served test_id=%s duration_ms=%s",
            test_id,
            round((time.perf_counter() - started_at) * 1000, 2),
        )
        return metadata

    def validate_submission(self, test_id, email, phone, ip="submission"):
        return self._verify_candidate_access(
            test_id=test_id,
            email=email,
            phone=phone,
            ip=ip,
            rate_limit_prefix="submit",
            allow_existing_result=True,
            late_submission_grace_seconds=600,
        )

    def validate_draft(self, test_id, email, phone, ip="draft"):
        return self._verify_candidate_access(
            test_id=test_id,
            email=email,
            phone=phone,
            ip=ip,
            rate_limit_prefix="draft",
            skip_rate_limit=True,
        )

    @staticmethod
    def update_status(test_id):
        test = Test.objects(id=test_id).first()
        if not test:
            raise TestAccessError("Test non trouvé", 404)
        try:
            start = datetime.strptime(
                f"{test.scheduledDate} {test.scheduledTime}",
                "%Y-%m-%d %H:%M",
            )
            end = start + timedelta(minutes=test.duration)
        except Exception as error:
            raise RuntimeError(
                f"Erreur lors du parsing de la date : {error}"
            ) from error
        if datetime.now() > end and test.status != "completed":
            test.status = "completed"
            test.updatedAt = datetime.utcnow()
            test.save()
            return (
                'Statut du test mis à jour à "terminé"',
                "completed",
            )
        return "Le test est toujours en cours", test.status

    def _validate_time_window(self, test, late_submission_grace_seconds=0):
        if not (
            test.scheduledDate
            and test.scheduledTime
            and test.duration
        ):
            return
        try:
            start = datetime.strptime(
                f"{test.scheduledDate} {test.scheduledTime}",
                "%Y-%m-%d %H:%M",
            )
            end = start + timedelta(minutes=int(test.duration))
            latest_allowed = end + timedelta(
                seconds=max(int(late_submission_grace_seconds or 0), 0)
            )
            if not start <= datetime.now() <= latest_allowed:
                raise TestAccessError("Test non accessible", 403)
        except TestAccessError:
            raise
        except Exception as error:
            logger.error("Test time window error: %s", error)

    def _deny(self, test_id, email, ip, reason):
        self.access_logger.enqueue({
            "status": "failed",
            "email": email,
            "test_id": test_id,
            "reason": reason,
            "ip": ip,
        })

    @staticmethod
    def normalize_digits(value):
        return "".join(
            character
            for character in (value or "")
            if character.isdigit()
        )

    @staticmethod
    def _normalize(value):
        return (value or "").strip().lower()
