"""The template, the OpenAPI spec, the map boxes, and the seed script stay in sync."""

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from gnssiw.regions import SEED_REGIONS

ROOT = Path(__file__).resolve().parents[1]


class CfnLoader(yaml.SafeLoader):
    """Load a CloudFormation/SAM template without resolving intrinsics."""


def _construct_cfn(loader, suffix, node):
    del suffix
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)


CfnLoader.add_multi_constructor("!", _construct_cfn)


def template():
    path = ROOT / "infra" / "template.yaml"
    return yaml.load(path.read_text(encoding="utf-8"), Loader=CfnLoader)


def openapi():
    path = ROOT / "docs" / "openapi.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_api_routes_match_the_openapi_spec():
    resources = template()["Resources"]
    sam_routes = set()
    for resource in resources.values():
        if resource.get("Type") != "AWS::Serverless::Function":
            continue
        events = resource.get("Properties", {}).get("Events") or {}
        for event in events.values():
            if event.get("Type") != "Api":
                continue
            props = event["Properties"]
            sam_routes.add((props["Method"].upper(), props["Path"]))

    spec_routes = set()
    for path, methods in openapi()["paths"].items():
        for method in methods:
            if method in {"get", "post", "put", "delete", "patch"}:
                spec_routes.add((method.upper(), path))

    assert sam_routes == spec_routes


def test_tables_keys_queue_and_state_machine():
    resources = template()["Resources"]
    expected = {
        "RegionsTable": [("regionId", "HASH")],
        "DailyCountsTable": [("pk", "HASH"), ("date", "RANGE")],
        "AnomaliesTable": [("date", "HASH"), ("sk", "RANGE")],
        "JobsTable": [("jobId", "HASH")],
        "SubscriptionsTable": [("subscriptionId", "HASH")],
    }
    for name, key_schema in expected.items():
        schema = resources[name]["Properties"]["KeySchema"]
        actual = [(item["AttributeName"], item["KeyType"]) for item in schema]
        assert actual == key_schema
        assert resources[name]["Properties"]["BillingMode"] == "PAY_PER_REQUEST"

    queue = resources["IngestQueue"]["Properties"]["RedrivePolicy"]
    assert queue["maxReceiveCount"] == 3
    reader_event = resources["ReaderFunction"]["Properties"]["Events"]["Ingest"]["Properties"]
    assert reader_event["ScalingConfig"]["MaximumConcurrency"] == 4

    definition = resources["AnalysisStateMachine"]["Properties"]["Definition"]
    assert definition["StartAt"] == "Detect"
    assert definition["States"]["Detect"]["Next"] == "CrossCheck"
    assert definition["States"]["CrossCheck"]["End"] is True
    assert "DetectorFunction.Arn" in definition["States"]["Detect"]["Resource"]
    assert "CrossCheckerFunction.Arn" in definition["States"]["CrossCheck"]["Resource"]


def test_each_function_packages_the_shared_library():
    resources = template()["Resources"]
    for logical_id, resource in resources.items():
        if resource.get("Type") != "AWS::Serverless::Function":
            continue
        if resource["Properties"].get("PackageType") == "Image":
            context = ROOT / "infra" / resource["Metadata"]["DockerContext"]
            dockerfile = (context / resource["Metadata"]["Dockerfile"]).read_text(encoding="utf-8")
            assert "shared/python/gnssiw" in dockerfile
            assert 'CMD ["handler.handler"]' in dockerfile
            continue
        assert resource["Metadata"]["BuildMethod"] == "makefile"
        code_uri = (ROOT / "infra" / resource["Properties"]["CodeUri"]).resolve()
        makefile = (code_uri / "Makefile").read_text(encoding="utf-8")
        assert f"build-{logical_id}:" in makefile
        assert "shared/python/gnssiw" in makefile
        assert (code_uri / "handler.py").is_file()


def test_map_regions_match_the_seed_boxes():
    documented = json.loads(
        (ROOT / "alert-show" / "web" / "regions.json").read_text(encoding="utf-8")
    )
    assert documented == [region.to_api() for region in SEED_REGIONS]


def test_seed_script_prints_regions_and_needs_a_table_to_write():
    script = ROOT / "scripts" / "seed_regions.py"
    printed = subprocess.run(
        [sys.executable, str(script)],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(printed.stdout)
    assert [region["id"] for region in payload["regions"]] == [
        "baltic",
        "black-sea",
        "north-atlantic",
        "north-pacific",
    ]
    # ``--write`` does PutItem now, so it must refuse to guess a table name
    # rather than reach for whatever account the shell happens to be in.
    environment = {key: value for key, value in os.environ.items() if key != "REGIONS_TABLE"}
    refused = subprocess.run(
        [sys.executable, str(script), "--write"],
        capture_output=True,
        text=True,
        env=environment,
    )
    assert refused.returncode != 0
    assert "REGIONS_TABLE" in refused.stderr


def _policy_names(policies: list) -> set[str]:
    names = set()
    for policy in policies:
        if isinstance(policy, dict):
            names.update(key for key in policy if key != "Version")
    return names


def test_the_alert_functions_can_reach_what_they_write():
    resources = template()["Resources"]
    checker = resources["CrossCheckerFunction"]["Properties"]
    names = _policy_names(checker["Policies"])
    assert {
        "DynamoDBCrudPolicy",
        "DynamoDBReadPolicy",
        "S3CrudPolicy",
        "SNSPublishMessagePolicy",
    } <= names
    assert checker["Environment"]["Variables"]["BEDROCK_MODEL_ID"]
    actions = []
    for policy in checker["Policies"]:
        if isinstance(policy, dict) and "Statement" in policy:
            for statement in policy["Statement"]:
                action = statement["Action"]
                actions.extend(action if isinstance(action, list) else [action])
    assert "bedrock:InvokeModel" in actions

    alert = resources["AlertApiFunction"]["Properties"]["Policies"]
    subscribe = []
    for policy in alert:
        if isinstance(policy, dict) and "Statement" in policy:
            for statement in policy["Statement"]:
                action = statement["Action"]
                subscribe.extend(action if isinstance(action, list) else [action])
    assert "sns:Subscribe" in subscribe

    website = resources["WebsiteBucket"]["Properties"]
    assert website["WebsiteConfiguration"]["IndexDocument"] == "index.html"
    assert website["PublicAccessBlockConfiguration"]["BlockPublicPolicy"] is False
    assert resources["WebsiteBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    assert "WebsiteUrl" in template()["Outputs"]


def test_the_detect_functions_can_reach_what_they_write():
    resources = template()["Resources"]
    api_env = resources["RequestHandlerFunction"]["Properties"]["Environment"]["Variables"]
    assert "PLANNER_FUNCTION" in api_env

    globals_env = template()["Globals"]["Function"]["Environment"]["Variables"]
    for name in ("REGIONS_TABLE", "DAILY_COUNTS_TABLE", "ANOMALIES_TABLE", "JOBS_TABLE"):
        assert name in globals_env

    outputs = template()["Outputs"]
    assert "RegionsTableName" in outputs
