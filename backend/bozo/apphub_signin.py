"""Cognito "Pre token generation" trigger → App Hub sign-in activity (vendored from davis190/app-hub clients/python; keep in sync). Vendor this file (self-contained; boto3 only).

A real sign-in (Hosted UI / Google, password) sends action "login"; a token refresh sends "session" (someone
still using the app on a sign-in that's still good), so App Hub can count active days. Only the user's email
and the app id are sent.

It can never block a sign-in: every error is swallowed, the AWS calls time out after 1 second with no retries,
and the event goes back to Cognito unchanged (no claims are added). Give the function a Timeout of 4 (Cognito
waits 5 s).

Template (SAM):

    SignInActivityFunction:
      Type: AWS::Serverless::Function
      Properties:
        Handler: apphub_signin.handler        # path within your CodeUri
        Timeout: 4
        Environment: { Variables: { APPHUB_APP: <app id in App Hub's apps.yaml> } }
        Policies:
          - Statement:
              - { Effect: Allow, Action: events:PutEvents, Resource: !Sub "arn:aws:events:${AWS::Region}:*:event-bus/apphub-usage" }
              - { Effect: Allow, Action: ssm:GetParameter, Resource: !Sub "arn:aws:ssm:${AWS::Region}:${AWS::AccountId}:parameter/apphub/usage_bus" }
    SignInActivityPermission:
      Type: AWS::Lambda::Permission
      Properties: { Action: lambda:InvokeFunction, FunctionName: !GetAtt SignInActivityFunction.Arn,
                    Principal: cognito-idp.amazonaws.com, SourceArn: !GetAtt <UserPool>.Arn }
    # and on the user pool: LambdaConfig: { PreTokenGeneration: !GetAtt SignInActivityFunction.Arn }
"""

from __future__ import annotations

import json
import os

SIGN_IN = {"TokenGeneration_HostedAuth", "TokenGeneration_Authentication", "TokenGeneration_NewPasswordChallenge",
           "TokenGeneration_AuthenticateDevice"}
_bus = os.environ.get("APPHUB_USAGE_BUS", "")
_events = None


def _send(action: str, email: str | None) -> None:
    global _bus, _events
    import boto3
    from botocore.config import Config

    cfg = Config(connect_timeout=1, read_timeout=1, retries={"max_attempts": 1})
    if not _bus:
        name = os.environ.get("APPHUB_USAGE_BUS_PARAM", "/apphub/usage_bus")
        _bus = boto3.client("ssm", config=cfg).get_parameter(Name=name)["Parameter"]["Value"]
    if _events is None:
        _events = boto3.client("events", region_name="us-east-1", config=cfg)
    detail = {"v": 1, "app": os.environ["APPHUB_APP"], "user": {"email": email} if email else {}, "action": action}
    _events.put_events(Entries=[{"Source": "apphub.usage", "DetailType": "app.event",
                                 "Detail": json.dumps(detail), "EventBusName": _bus}])


def handler(event, _context):
    try:
        src = event.get("triggerSource", "")
        action = "login" if src in SIGN_IN else "session" if src == "TokenGeneration_RefreshTokens" else None
        if action and os.environ.get("APPHUB_USAGE", "").lower() != "off":
            _send(action, ((event.get("request") or {}).get("userAttributes") or {}).get("email"))
    except Exception as e:  # never block a sign-in
        print(json.dumps({"apphub_signin": "skipped", "error": type(e).__name__}))
    return event
