"""같은 일정 서비스의 상태·제한 복구·자동 복구 기록을 한 곳에서 읽는다."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener
from uuid import uuid4


ALARM_NAME = "meeting-service-unhealthy"
TERMINAL = {"Success", "Failed", "Cancelled", "TimedOut"}


class AwsError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__("AWS CLI 호출 실패: " + code + " (권한·접속·준비 상태 확인)")

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None

def emit(stage, **values):
    print(json.dumps({"stage": stage, **values}, ensure_ascii=False), flush=True)

def utc_now():
    return datetime.now(timezone.utc).isoformat()

def milliseconds(value):
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)

def save(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


class RecoveryLab:
    def __init__(self, *, action, profile, region, account_id, instance_id, service_url, watch_seconds):
        self.action, self.profile, self.region = action, profile, region
        self.account_id, self.instance_id, self.service_url = account_id, instance_id, service_url
        self.watch_seconds, self.poll_seconds = watch_seconds, 10
        self.outputs = Path(__file__).resolve().parent / "outputs"


    def target_settings(self):
        """다른 계정·인스턴스·주소의 실행 기록이 섞이지 않게 한다."""
        address = urlsplit(self.service_url)
        if self.action not in {"status", "recover", "watch"}:
            raise ValueError("ACTION은 status, recover, watch 중에서 고르세요.")
        if type(self.watch_seconds) is not int or not 1 <= self.watch_seconds <= 1800:
            raise ValueError("WATCH_SECONDS는 1~1800초의 정수여야 합니다.")
        if (not re.fullmatch(r"\d{12}", self.account_id) or not re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", self.instance_id)
                or not self.profile.strip() or self.region != "ap-northeast-2"):
            raise ValueError("기존 AWS 계정·서울 리전·프로필·EC2 ID를 먼저 입력하세요.")
        if (address.scheme != "https" or not address.hostname or "YOUR-" in self.service_url
                or address.username or address.password or address.query or address.fragment
                or address.path not in {"", "/"}):
            raise ValueError("SERVICE_URL에는 기존 서비스의 HTTPS 기본 주소를 입력하세요.")
        return {"profile": self.profile, "region": self.region, "account": self.account_id,
                "instance": self.instance_id, "service_url": self.service_url.rstrip("/")}

    def aws(self, *arguments, timeout=20):
        """기존 CLI 인증을 쓴다. 조치 전송 자체는 자동 재시도하지 않는다."""
        environment = {**os.environ, "AWS_MAX_ATTEMPTS": "1", "AWS_RETRY_MODE": "standard", "AWS_PAGER": ""}
        value = subprocess.run(["aws", *arguments, "--profile", self.profile, "--region", self.region,
                                "--output", "json", "--no-cli-pager"], capture_output=True,
                               text=True, timeout=timeout, env=environment)
        if value.returncode:
            if arguments[:2] == ("ssm", "get-command-invocation") and "InvocationDoesNotExist" in value.stderr:
                return None  # 전송 직후 조회 기록이 아직 보이지 않을 수 있다.
            # 원문 CLI 오류나 인증 관련 내용을 출력·보관하지 않는다.
            category = re.search(r"An error occurred \(([A-Za-z0-9]+)\)", value.stderr)
            raise AwsError(category.group(1) if category else "cli_unavailable")
        try:
            return json.loads(value.stdout)
        except ValueError as error:
            raise AwsError("invalid_json") from error

    def journal(self, target):
        self.outputs.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(json.dumps(target, sort_keys=True).encode()).hexdigest()[:20]
        path = self.outputs / ("recovery-" + key + ".json")
        state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
            "target": target, "started_at": utc_now(), "manual": {}, "watch": {}}
        if state.get("target") != target:
            raise ValueError("보관 기록의 대상이 현재 설정과 다릅니다.")
        if not all(isinstance(state.get(key), dict) for key in ("manual", "watch")):
            raise ValueError("보관 기록의 형식을 확인하세요. 기존 명령 기록은 삭제하지 않습니다.")
        return path, state

    def public_state(self, target):
        """현재 공개 응답을 따로 읽는다. SSM 성공과 서비스 정상을 합치지 않는다."""
        result = {}
        for name in ("health", "version"):
            try:
                with build_opener(NoRedirect()).open(target["service_url"] + "/api/" + name, timeout=4) as response:
                    result[name] = {"code": response.status, "value": json.loads(response.read(65537))}
            except (HTTPError, URLError, TimeoutError, ValueError, OSError):
                result[name] = {"code": None, "value": None}
        return result

    def invocation(self, command_id, document):
        value = self.aws("ssm", "get-command-invocation", "--command-id", command_id, "--instance-id", self.instance_id)
        if value is not None and (value.get("CommandId") != command_id or value.get("InstanceId") != self.instance_id
                                  or value.get("DocumentName") != document):
            raise ValueError("반환된 명령·문서·대상이 현재 실험과 다릅니다.")
        return value

    def summarize(self, value, document, target):
        rows = []
        for line in value.get("StandardOutputContent", "").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("stage") == ("status" if document == "MeetingServiceStatus" else "recovery"):
                rows.append(row)
        row = rows[-1] if rows else {}
        fields = {key: row[key] for key in ("status", "reason", "incident_id", "expected_tag", "observed_tag",
                  "api_state", "health_status", "restart_count") if key in row}
        if not fields:
            fields = {"status": "unconfirmed", "reason": "missing_helper_result"}
        current = self.public_state(target)
        expected = row.get("expected_tag")
        public_ok = (isinstance(expected, str) and bool(expected) and current["health"]["code"] == 200
                     and isinstance(current["health"]["value"], dict) and current["health"]["value"].get("status") == "ok"
                     and current["version"]["code"] == 200
                     and isinstance(current["version"]["value"], dict)
                     and current["version"]["value"].get("app_version") == expected)
        return {"ssm_status": value.get("Status"), "return_code": value.get("ResponseCode"),
                "service": fields, "public": current, "public_current_version_ok": public_ok,
                "recovery_verified": value.get("Status") == "Success" and value.get("ResponseCode") == 0
                            and row.get("status") == "verified" and row.get("observed_tag") == expected and public_ok}

    def wait_for_command(self, record, document, target, path, state, seconds=180):
        """대기·미확인 뒤 다시 Run해도 같은 Command ID를 읽고 재전송하지 않는다."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = self.invocation(record["command_id"], document)
            if value is not None and value.get("Status") in TERMINAL:
                record.update(phase="finished", observed_at=utc_now(), result=self.summarize(value, document, target))
                save(path, state)
                return record["result"]
            time.sleep(2)
        record["phase"] = "unconfirmed"
        save(path, state)
        return {"ssm_status": "unconfirmed", "recovery_verified": False, "command_id": record["command_id"]}

    def manual(self, action, target, path, state):
        document = "MeetingServiceStatus" if action == "status" else "MeetingServiceRecover"
        record = state["manual"].get(action)
        # 정상 상태 조회는 새로 읽고, 복구·미확인 조회는 기존 실행을 다시 확인한다.
        retry_rejected = record and record.get("phase") == "rejected"
        if record and not retry_rejected and (action == "recover" or record.get("phase") != "finished"):
            if not record.get("command_id"):
                matches = self.aws("ssm", "list-commands", "--instance-id", self.instance_id,
                              "--filters", "key=DocumentName,value=" + document)["Commands"]
                matches = [row for row in matches if row.get("Comment") == record["comment"]
                           and row.get("DocumentName") == document and row.get("InstanceIds") == [self.instance_id]]
                if len(matches) != 1:
                    emit("unconfirmed", incident_id=record.get("incident_id"), reason="같은 사고의 명령 기록을 확인하세요. 재전송하지 않았습니다.")
                    return
                record["command_id"] = matches[0]["CommandId"]
                save(path, state)
        else:
            # 명시적으로 거절된 전송은 설정을 고친 뒤 같은 사고로 다시 요청할 수 있다.
            incident = record.get("incident_id") if retry_rejected else (uuid4().hex if action == "recover" else None)
            record = record if retry_rejected else {"incident_id": incident, "created_at": utc_now(),
                "comment": "meeting-lab-" + action + ":" + (incident or uuid4().hex)}
            record["phase"] = "prepared"
            state["manual"][action] = record
            save(path, state)  # 응답이 유실돼도 새 사고를 자동으로 만들지 않는다.
            arguments = ["ssm", "send-command", "--document-name", document, "--document-version", "1",
                         "--instance-ids", self.instance_id, "--comment", record["comment"], "--timeout-seconds", "60"]
            if incident:
                arguments.extend(["--parameters", json.dumps({"IncidentId": [incident]})])
            try:
                sent = self.aws(*arguments)["Command"]
            except (AwsError, OSError, subprocess.TimeoutExpired) as error:
                rejected = isinstance(error, FileNotFoundError) or (isinstance(error, AwsError) and error.code in {
                    "AccessDeniedException", "AccessDenied", "InvalidDocument", "InvalidInstanceId", "InvalidParameters"})
                reason = "aws_not_installed" if isinstance(error, FileNotFoundError) else getattr(error, "code", type(error).__name__)
                record["phase"] = "rejected" if rejected else "unconfirmed"
                record["reason"] = reason
                save(path, state)
                emit(record["phase"], incident_id=incident,
                     reason=reason if rejected else "전송 결과가 미확인입니다. 다음 Run도 같은 사고를 조회합니다.")
                return
            record.update(phase="submitted", command_id=sent["CommandId"])
            save(path, state)
        emit("command", action=action, command_id=record["command_id"], incident_id=record.get("incident_id"))
        emit("result", **self.wait_for_command(record, document, target, path, state))

    def watch(self, target, path, state):
        """경보·Lambda·기존 SSM의 실제 기록을 읽는다. 복구 명령은 보내지 않는다."""
        record = state["watch"]
        record.setdefault("started_at", utc_now())
        save(path, state)
        if record.get("command_id"):
            # 이미 접수된 자동 명령은 재조회한다. 새로운 장애 실험으로 세지 않는다.
            existing = self.wait_for_command(record, "MeetingServiceRecover", target, path, state, seconds=self.watch_seconds)
            emit("existing_automatic_result", original_watch_started_at=record["started_at"],
                 new_experiment=False, **existing)
            return
        deadline, last = time.monotonic() + self.watch_seconds, None
        while time.monotonic() < deadline:
            alarm = self.aws("cloudwatch", "describe-alarms", "--alarm-names", ALARM_NAME)["MetricAlarms"]
            if len(alarm) != 1 or not alarm[0].get("ActionsEnabled"):
                raise ValueError("기존 경보와 자동 조치 준비 상태를 확인하세요.")
            alarm = alarm[0]
            stamp = alarm.get("StateUpdatedTimestamp")
            if (not record.get("alarm_at") and alarm.get("StateValue") == "ALARM"
                    and isinstance(stamp, str) and milliseconds(stamp) < milliseconds(record["started_at"])):
                raise ValueError("이전 ALARM이 남아 있습니다. 서비스·경보가 정상으로 돌아온 뒤 새 실험을 준비하세요.")
            if (alarm.get("StateValue") == "ALARM" and isinstance(stamp, str)
                    and milliseconds(stamp) >= milliseconds(record["started_at"])):
                record["alarm_at"] = stamp
                save(path, state)
            current = alarm.get("StateValue")
            if current != last:
                emit("watch", alarm=current, alarm_at=record.get("alarm_at"), recovery_requested=False)
                last = current
            if record.get("alarm_at") and not record.get("command_id"):
                events = self.aws("logs", "filter-log-events", "--log-group-name", "/aws/lambda/meeting-service-recovery",
                             "--start-time", str(milliseconds(record["alarm_at"])), "--filter-pattern", '"dispatch"')["events"]
                for event in events:
                    if event.get("timestamp", 0) < max(milliseconds(record["started_at"]), milliseconds(record["alarm_at"])):
                        continue
                    try:
                        dispatch = json.loads(event["message"].strip())
                    except ValueError:
                        continue
                    if (not isinstance(dispatch, dict) or dispatch.get("stage") != "dispatch" or dispatch.get("status") != "submitted"
                            or not re.fullmatch(r"[a-f0-9]{32,64}", str(dispatch.get("incident_id", "")))
                            or not re.fullmatch(r"[a-f0-9-]{36}", str(dispatch.get("command_id", "")))):
                        continue
                    command = self.aws("ssm", "list-commands", "--command-id", dispatch["command_id"])["Commands"]
                    if len(command) == 1 and (command[0].get("DocumentName") == "MeetingServiceRecover"
                            and command[0].get("InstanceIds") == [self.instance_id]
                            and command[0].get("Comment") == "meeting-recovery:" + dispatch["incident_id"]
                            and command[0].get("Parameters", {}).get("IncidentId") == [dispatch["incident_id"]]
                            and isinstance(command[0].get("RequestedDateTime"), str)
                            and milliseconds(command[0]["RequestedDateTime"]) >= max(
                                milliseconds(record["started_at"]), milliseconds(record["alarm_at"]))):
                        record.update(command_id=dispatch["command_id"], incident_id=dispatch["incident_id"],
                                      lambda_log_at=event["timestamp"])
                        save(path, state)
                        emit("lambda_dispatch", command_id=record["command_id"], incident_id=record["incident_id"])
                        break
            if record.get("command_id"):
                value = self.wait_for_command(record, "MeetingServiceRecover", target, path, state,
                                         seconds=max(0, deadline - time.monotonic()))
                emit("automatic_result", automatic_verified=value["recovery_verified"], **value)
                return
            time.sleep(self.poll_seconds)
        emit("unconfirmed", reason="관찰 시간 안에 자동 복구를 확인하지 못했습니다.", recovery_requested=False)

    def run(self):
        try:
            target = self.target_settings()
            if self.aws("sts", "get-caller-identity")["Account"] != self.account_id:
                raise ValueError("CLI로 연결한 AWS 계정이 현재 설정과 다릅니다.")
            path, state = self.journal(target)
            emit("experiment", action=self.action, record=str(path))
            lock = path.with_suffix(".lock")
            try:
                descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError as error:
                raise ValueError("같은 실험이 실행 중이거나 이전 Run이 중단됐습니다. 기존 명령·실행을 먼저 확인하세요.") from error
            try:
                if self.action == "watch":
                    self.watch(target, path, state)
                else:
                    self.manual(self.action, target, path, state)
            finally:
                os.close(descriptor)
                lock.unlink()
            return 0
        except (ValueError, AwsError, OSError, subprocess.TimeoutExpired) as error:
            emit("guide", reason=str(error) if isinstance(error, (ValueError, AwsError)) else type(error).__name__)
            return 1
