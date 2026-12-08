"""Settings site (cloud/): email-code sign-in triggers and the profile API."""
import importlib.util
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cloud" / "app"))
import auth  # noqa: E402
from spx_quant import htmlmail  # noqa: E402

HAVE_MOTO = all(importlib.util.find_spec(m) for m in ("boto3", "moto"))


def ev(trigger, **request):
    return {"triggerSource": trigger, "request": request, "response": {}}


class DefineTest(unittest.TestCase):
    def step(self, **req):
        return auth.handler(ev("DefineAuthChallenge_Authentication", **req), None)["response"]

    def test_first_step_asks_for_the_code(self):
        r = self.step(session=[])
        self.assertEqual((r["challengeName"], r["issueTokens"], r["failAuthentication"]), ("CUSTOM_CHALLENGE", False, False))

    def test_right_code_gets_tokens(self):
        self.assertTrue(self.step(session=[{"challengeName": "CUSTOM_CHALLENGE", "challengeResult": True}])["issueTokens"])

    def test_three_wrong_codes_fail(self):
        wrong = {"challengeName": "CUSTOM_CHALLENGE", "challengeResult": False}
        self.assertEqual(self.step(session=[wrong, wrong])["challengeName"], "CUSTOM_CHALLENGE")
        self.assertTrue(self.step(session=[wrong] * 3)["failAuthentication"])

    def test_uninvited_email_fails(self):
        r = self.step(session=[], userNotFound=True)
        self.assertTrue(r["failAuthentication"])
        self.assertNotIn("challengeName", r)


class CodeTest(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.send = lambda to, code: self.sent.append((to, code))

    def test_the_code_email_is_a_card_with_the_code_and_a_plain_text_twin(self):
        subject, text, html = auth.code_message("482913")
        self.assertEqual(subject, "StormGlass sign-in code: 482913")
        for body in (text, html):
            self.assertIn("482913", body)
            self.assertIn("10 minutes", body)
        self.assertIn("STORMGLASS", html)
        self.assertIn(htmlmail.LINES, html)   # the same sea as every other email
        for banned in ("<style", "class=", "<script", "__CODE__"):
            self.assertNotIn(banned, html)
        with mock.patch.object(auth, "smtp_creds", return_value={"user": "bot@example.com", "password": "x"}), \
                mock.patch.object(auth.smtplib, "SMTP") as smtp:
            auth.send_code("me@example.com", "482913")
        msg = smtp.return_value.__enter__.return_value.send_message.call_args[0][0]
        self.assertEqual([part.get_content_type() for part in msg.iter_parts()], ["text/plain", "text/html"])

    def create(self, session):
        e = ev("CreateAuthChallenge_Authentication", session=session, userAttributes={"email": "me@example.com"})
        return auth.create(e, self.send)["response"]

    def test_code_is_six_digits_emailed_once_and_kept_private(self):
        r = self.create([])
        code = r["privateChallengeParameters"]["code"]
        self.assertRegex(code, r"^\d{6}$")
        self.assertEqual(self.sent, [("me@example.com", code)])
        self.assertNotIn(code, json.dumps(r["publicChallengeParameters"]))

    def test_a_retry_reuses_the_code_without_a_second_email(self):
        first = self.create([])
        meta = first["challengeMetadata"]
        again = self.create([{"challengeName": "CUSTOM_CHALLENGE", "challengeResult": False, "challengeMetadata": meta}])
        self.assertEqual(again["privateChallengeParameters"], first["privateChallengeParameters"])
        self.assertEqual(len(self.sent), 1)

    def test_verify_compares_the_answer(self):
        check = lambda a: auth.handler(ev("VerifyAuthChallengeResponse_Authentication", challengeAnswer=a,
                                          privateChallengeParameters={"code": "042117"}), None)["response"]["answerCorrect"]
        self.assertTrue(check(" 042117 "))
        self.assertFalse(check("42117"))
        self.assertFalse(check(""))


@unittest.skipUnless(HAVE_MOTO, "pip install -r cloud/requirements-dev.txt")
class ApiTest(unittest.TestCase):
    def setUp(self):
        from moto import mock_aws
        self.env = mock.patch.dict(os.environ, {"USERS_TABLE": "stormglass-users", "CLIENT_ID": "abc123", "AWS_REGION": "us-west-2",
                                                "AWS_DEFAULT_REGION": "us-west-2", "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x"})
        self.env.start()
        self.aws = mock_aws()
        self.aws.start()
        import boto3
        boto3.client("dynamodb").create_table(TableName="stormglass-users", BillingMode="PAY_PER_REQUEST",
                                              AttributeDefinitions=[{"AttributeName": "email", "AttributeType": "S"}],
                                              KeySchema=[{"AttributeName": "email", "KeyType": "HASH"}])
        import api
        api._table = None
        self.api = api

    def tearDown(self):
        self.aws.stop()
        self.env.stop()

    def call(self, route, body=None, email="Me@Example.com", verified="true", query=None, raw=None, **claims):
        e = {"routeKey": route, "body": raw if raw is not None else (json.dumps(body) if body is not None else None),
             "queryStringParameters": query,
             "requestContext": {"authorizer": {"jwt": {"claims": {"email": email, "email_verified": verified, **claims}}}} if email else {}}
        r = self.api.handler(e, None)
        return r["statusCode"], (json.loads(r["body"]) if r["headers"]["Content-Type"] == "application/json" else r["body"])

    def act(self, token, **extra):
        r = self.api.handler({"routeKey": "POST /api/act", "body": json.dumps({"t": token, **extra})}, None)
        return r["statusCode"], json.loads(r["body"])

    def test_an_email_button_queues_the_answer_once_without_signing_in(self):
        import boto3
        from datetime import datetime, timezone
        from spx_quant import actions
        boto3.client("s3").create_bucket(Bucket="logs-t", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
        boto3.client("ssm").put_parameter(Name="/stormglass/actions/key", Value="k" * 32, Type="SecureString")
        with mock.patch.dict(os.environ, {"LOG_BUCKET": "logs-t", "ACTION_PARAM": "/stormglass/actions/key", "RUNNER_FUNCTION": "r"}):
            self.api._key = None
            now = datetime.now(timezone.utc)
            took = actions.sign("k" * 32, "me@example.com", "A1", "modified", now)
            self.assertEqual(self.act(took)[0], 400)                       # how many lots?
            status, out = self.act(took, contracts=2, price=7.05)
            self.assertEqual((status, out["text"]), (200, "MODIFIED 2 @ 7.05"))
            self.act(took, contracts=2, price=7.05)                         # a second tap: same object, recorded once
            self.assertEqual(self.act(actions.sign("bad" * 11, "me@example.com", "A1", "accepted", now))[0], 400)
            self.assertEqual(self.act(took, contracts=2, admin=True)[0], 400)
        got = boto3.client("s3").list_objects_v2(Bucket="logs-t", Prefix="actions/").get("Contents", [])
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["Key"].startswith("actions/me@example.com/site-"))

    def test_page_is_served_with_the_client_id(self):
        status, html = self.call("GET /", email=None)
        self.assertEqual(status, 200)
        self.assertIn('"abc123"', html)
        self.assertNotIn("__CLIENT_ID__", html)

    def test_fonts_come_from_the_site_and_nothing_else_is_reachable_there(self):
        import base64
        ask = lambda name: self.api.handler({"routeKey": "GET /fonts/{file}", "pathParameters": {"file": name}}, None)
        r = ask("fraunces.woff2")
        self.assertEqual((r["statusCode"], r["isBase64Encoded"], r["headers"]["Content-Type"]), (200, True, "font/woff2"))
        self.assertEqual(base64.b64decode(r["body"])[:4], b"wOF2")
        self.assertIn("immutable", r["headers"]["Cache-Control"])
        self.assertEqual(r["headers"]["X-Content-Type-Options"], "nosniff")
        for name in ("api.py", "../api.py", "LICENSE.txt", "", "fraunces.woff2/../../api.py"):
            self.assertEqual(ask(name)["statusCode"], 404)
        self.assertEqual(self.api.handler({"routeKey": "GET /fonts/{file}"}, None)["statusCode"], 404)

    def test_page_loads_nothing_from_a_third_party_and_has_no_inline_styles(self):
        r = self.api.handler({"routeKey": "GET /"}, None)
        csp, html = r["headers"]["Content-Security-Policy"], r["body"]
        self.assertIn("font-src 'self'", csp)
        self.assertIn("default-src 'none'", csp)
        for banned in ("fonts.googleapis", "fonts.gstatic", "cdn.", " style=", "onclick=", "innerHTML", "eval("):
            self.assertNotIn(banned, html)
        for name in re.findall(r"url\(/fonts/([\w.-]+)\)", html):   # every font the page asks for is one the site serves
            self.assertIn(name, self.api.FONTS)
        self.assertEqual(len(self.api.FONTS), 3)

    def test_number_fields_take_any_amount(self):
        # min="1" with step="1000" made the browser refuse 150000 ("nearest valid values are 149001 and 150001")
        html = self.api.handler({"routeKey": "GET /"}, None)["body"]
        field = re.search(r'<input id="net_liq"[^>]*>', html)[0]
        self.assertIn('step="any"', field)
        self.assertNotIn('step="1000"', html)

    def test_new_user_sees_defaults_then_saves(self):
        status, p = self.call("GET /api/profile")
        self.assertEqual((status, p["saved"], p["email"], p["bp_cap_pct"]), (200, False, "me@example.com", 0.08))
        status, saved = self.call("PUT /api/profile", {"net_liq": 150000, "margin_type": "portfolio", "bp_cap_pct": 0.08,
                                                       "max_worst_case_pct": 0.05, "monday_email": False})
        self.assertEqual((status, saved["delta_theta_limit"], saved["monday_email"], saved["alerts"]), (200, 2.0, False, True))
        _, p = self.call("GET /api/profile")
        self.assertEqual((p["saved"], p["net_liq"], p["margin_type"]), (True, 150000.0, "portfolio"))

    def test_same_rules_as_the_command_line(self):
        status, r = self.call("PUT /api/profile", {"net_liq": 50000, "margin_type": "portfolio"})
        self.assertEqual(status, 400)
        self.assertIn("portfolio margin needs at least $100,000", r["error"])
        self.assertEqual(self.call("PUT /api/profile", {"net_liq": 50000, "margin_type": "reg_t", "bp_cap_pct": 1.5})[0], 400)
        self.assertEqual(self.call("PUT /api/profile", {"net_liq": 50000, "margin_type": "reg_t", "alerts": "yes"})[0], 400)
        self.assertFalse(self.call("GET /api/profile")[1]["saved"])

    def test_the_email_comes_from_the_token_not_the_body(self):
        self.assertEqual(self.call("PUT /api/profile", {"net_liq": 200000, "margin_type": "reg_t", "email": "someone@else.com"})[0], 400)
        self.call("PUT /api/profile", {"net_liq": 200000, "margin_type": "reg_t"})
        self.call("PUT /api/profile", {"net_liq": 300000, "margin_type": "reg_t"}, email="other@example.com")
        import boto3
        keys = sorted(i["email"]["S"] for i in boto3.client("dynamodb").scan(TableName="stormglass-users")["Items"])
        self.assertEqual(keys, ["me@example.com", "other@example.com"])
        self.assertEqual(self.call("GET /api/profile")[1]["net_liq"], 200000.0)

    def test_no_token_no_profile(self):
        self.assertEqual(self.call("GET /api/profile", email=None)[0], 401)

    def test_unverified_or_odd_identities_are_refused(self):
        self.assertEqual(self.call("GET /api/profile", verified="false")[0], 401)
        self.assertEqual(self.call("GET /api/profile", email="../x@example.com")[0], 401)
        self.assertEqual(self.call("GET /api/profile", email="a@b.com/../../c")[0], 401)
        self.assertEqual(self.call("GET /api/profile", token_use="access")[0], 401)

    def test_bad_input_is_rejected_before_anything_is_saved(self):
        ok = {"net_liq": 200000, "margin_type": "reg_t"}
        self.assertEqual(self.call("PUT /api/profile", {**ok, "is_admin": True})[0], 400)
        self.assertEqual(self.call("PUT /api/profile", [ok])[0], 400)
        self.assertEqual(self.call("PUT /api/profile", {**ok, "net_liq": True})[0], 400)
        self.assertEqual(self.call("PUT /api/profile", {**ok, "net_liq": "1e400"})[0], 400)
        self.assertEqual(self.call("PUT /api/profile", raw="{" + " " * 5000 + "}")[0], 413)
        self.assertEqual(self.call("PUT /api/profile", raw="not json")[0], 400)
        self.assertFalse(self.call("GET /api/profile")[1]["saved"])

    def test_page_carries_security_headers_and_a_fresh_nonce(self):
        e = {"routeKey": "GET /"}
        h1, h2 = self.api.handler(e, None), self.api.handler(e, None)
        csp = h1["headers"]["Content-Security-Policy"]
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertEqual(h1["headers"]["X-Frame-Options"], "DENY")
        nonce = re.search(r"nonce-([\w-]+)", csp)[1]
        self.assertIn(f'<script nonce="{nonce}">', h1["body"])
        self.assertNotEqual(nonce, re.search(r"nonce-([\w-]+)", h2["headers"]["Content-Security-Policy"])[1])

    def test_portfolio_reads_only_the_signed_in_users_log(self):
        from datetime import datetime
        from spx_quant import clock, mark, pipeline
        from tests.helpers import MARK_TIME, PARAMS, memdb, pm150, replay
        conn = memdb()
        a = pipeline.scan(conn, replay(), pm150(), PARAMS, "13:25", send=False).alert
        mark.run(conn, replay(MARK_TIME), PARAMS)
        asked = []
        with mock.patch.object(self.api, "log", lambda email, tmp: asked.append(email) or conn), \
                mock.patch("spx_quant.clock.now_utc", lambda: clock.local_to_utc("PT", datetime(2026, 9, 28, 14, 0))):
            status, pf = self.call("GET /api/portfolio", query={"book": "paper"})
        self.assertEqual((status, asked), (200, ["me@example.com"]))
        self.assertEqual((pf["ready"], pf["totals"]["open"], pf["open"][0]["id"]), (True, 1, a["alert_id"]))
        self.assertEqual(pf["open"][0]["title"], "XSP strangle")   # named the way the emails name it
        self.assertEqual(self.call("GET /api/portfolio", query={"book": "../x"})[0], 400)

    def test_portfolio_as_of_a_past_date(self):
        from datetime import datetime
        from spx_quant import clock, mark, pipeline
        from tests.helpers import MARK_TIME, PARAMS, memdb, pm150, replay
        conn = memdb()
        pipeline.scan(conn, replay(), pm150(), PARAMS, "13:25", send=False)
        mark.run(conn, replay(MARK_TIME), PARAMS)
        keep = type("Keep", (), {"__getattr__": lambda _, n: getattr(conn, n), "close": lambda _: None})()   # survives the API's close
        with mock.patch.object(self.api, "log", lambda email, tmp: keep), \
                mock.patch("spx_quant.clock.now_utc", lambda: clock.local_to_utc("PT", datetime(2026, 9, 28, 14, 0))):
            _, now = self.call("GET /api/portfolio", query={"book": "paper"})
            _, before = self.call("GET /api/portfolio", query={"book": "paper", "asof": "2026-09-01"})
            _, ahead = self.call("GET /api/portfolio", query={"book": "paper", "asof": "2027-01-01"})
            bad = self.call("GET /api/portfolio", query={"book": "paper", "asof": "last week"})
        self.assertEqual((now["past"], now["totals"]["open"]), (False, 1))
        self.assertEqual((before["past"], before["asof"], before["marked"], before["open"]), (True, "2026-09-01", None, []))
        self.assertEqual((ahead["past"], ahead["asof"]), (False, now["asof"]))   # never past today
        self.assertEqual(bad[0], 400)

    def test_no_log_yet(self):
        with mock.patch.object(self.api, "log", lambda email, tmp: None):
            status, pf = self.call("GET /api/portfolio")
        self.assertEqual((status, pf["ready"]), (200, False))



class GuideTest(unittest.TestCase):
    """docs/operations.md tells a person which outputs and parameters to copy; a renamed one must fail here."""
    root = Path(__file__).resolve().parents[1]

    def names(self, template, section):
        body = (self.root / "cloud" / template).read_text().split(f"\n{section}:\n")[1].split("\n\n")[0]
        return set(re.findall(r"^  (\w+):", body, re.M))

    def test_the_deploy_guide_names_what_the_templates_define(self):
        guide = (self.root / "docs" / "operations.md").read_text().split("## Deploy guide")[1].split("\n## ")[0]
        have = self.names("template.yaml", "Outputs") | self.names("bootstrap.yaml", "Outputs")
        for out in ("SiteUrl", "RunnerFunctionName", "ShadowFunctionName", "RoleArn"):
            self.assertIn(out, have)
            self.assertIn(f"`{out}`", guide)
        text = (self.root / "cloud" / "template.yaml").read_text()
        for word in ("/stormglass/smtp", "/stormglass/tastytrade", "/stormglass/pilot", "FunctionName: stormglass-runner",
                     "FunctionName: stormglass-shadow", "stormglass-logs-${AWS::AccountId}"):
            self.assertIn(word, text)
        for word in ("/stormglass/smtp/*", "/stormglass/tastytrade/*", "/stormglass/pilot/*", "stormglass-logs-<account id>"):
            self.assertIn(word, guide)


class PermissionsTest(unittest.TestCase):
    """moto does not enforce IAM, so a permission written on the wrong function passes every other test.
    The pilot-address permission once landed on the sign-in function; the digests then mailed nobody."""
    text = (Path(__file__).resolve().parents[1] / "cloud" / "template.yaml").read_text()

    def block(self, name):
        return re.search(rf"^  {name}:\n(.*?)(?=^  \w+:\n|\Z)", self.text, re.M | re.S)[1]

    def test_each_function_may_read_the_parameters_its_code_reads(self):
        reads = {"AuthFunction": ["parameter${SmtpParam}/*"],
                 "ApiFunction": ["parameter/stormglass/actions/key"],
                 "DigestFunction": ["parameter${SmtpParam}/*", "parameter/stormglass/pilot/email", "parameter/stormglass/actions/key"],
                 "AlarmFunction": ["parameter${SmtpParam}/*", "parameter/stormglass/pilot/email"],
                 "RunnerFunction": ["parameter${SmtpParam}", "parameter/stormglass/tastytrade", "parameter/stormglass/pilot",
                                    "parameter/stormglass/actions"],
                 "ShadowFunction": ["parameter/stormglass/tastytrade"]}
        for function, parameters in reads.items():
            for parameter in parameters:
                self.assertIn(parameter, self.block(function), function)

    def test_the_digest_function_reads_the_address_its_code_asks_for(self):
        code = (Path(__file__).resolve().parents[1] / "cloud" / "sched" / "digests.py").read_text()
        name = re.search(r'get_parameter\(Name="([^"]+)"', code)[1]
        digests = self.block("DigestFunction")
        self.assertIn("Action: ssm:GetParameter\n", digests)
        self.assertIn(f":parameter{name}\n", digests)
        self.assertNotIn("pilot", self.block("AuthFunction"))   # sign-in never reads it

    def test_every_scheduled_function_reports_its_failures_and_the_runner_never_retries(self):
        for function in ("RunnerFunction", "DigestFunction", "ShadowFunction"):
            self.assertIn("OnFailure: {Type: Lambda, Destination: !GetAtt AlarmFunction.Arn}", self.block(function), function)
        self.assertIn("MaximumRetryAttempts: 0", self.block("RunnerFunction").split("Environment:")[0])


if __name__ == "__main__":
    unittest.main()
