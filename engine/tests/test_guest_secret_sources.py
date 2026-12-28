"""Which values in a guest's files are secrets: what a name says of one, and what is in a text, a document or a file."""

import json
import random
import tracemalloc
from base64 import b32encode, b64decode, b64encode, encodebytes, urlsafe_b64encode
from collections.abc import Callable
from hashlib import sha256
from itertools import batched
from string import ascii_letters, digits, punctuation
from urllib.parse import quote

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, generate_private_key
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from app.core.json_types import JsonObject, JsonValue, json_object_from
from app.services.guest_secret_copies import SecretCopies
from app.services.guest_secret_sources import config_secrets, file_secrets, login_secrets
from app.services.isolated_calls import IsolatedCalls
from guest_config_fakes import another_process
from secret_copy_fakes import hidden, make_key

__all__ = ["another_process"]

SHORT = "hunter2"
MODEL = "gpt-4o-2024-08-06"
SERVERS = frozenset({"crm"})


def _server(**fields: JsonValue) -> JsonObject:
    server: JsonObject = {**fields}
    return {"mcp": {"servers": {"crm": server}}}


def _in_config(config: JsonObject) -> SecretCopies:
    return SecretCopies(of_guest=config_secrets(config, free=False, source_tool_names=SERVERS))


@pytest.mark.parametrize(
    "config",
    [
        {"models": {"providers": {"mine": {"apiKey": SHORT}}}},
        {"models": {"providers": {"mine": {"apiKey": f"  {SHORT}\n"}}}},
        {"models": {"providers": {"mine": {"headers": {"X-Api-Key": SHORT}}}}},
        {"models": {"providers": {"mine": {"baseUrl": f"https://bob:{SHORT}@llm.example.com/v1"}}}},
        {"env": {"DB_PASSWORD": SHORT}},
        {"env": {"KEY": SHORT}},
        _server(args=["--key", SHORT]),
        _server(env={"CRM": f"key: {SHORT}\nvalues: 250\n"}),
        _server(env={"CRM": f"<key>{SHORT}</key>\n"}),
        _server(args=["-c", f"aws ecs run-task --env Key=DB_PASSWORD,Value={SHORT}"]),
        *({"env": {name: SHORT}} for name in ("WORKSPACE_KEY", "STEAM_KEY", "PROJECT_KEY_PASSWORD")),
        {"env": {"vars": {"SMTP_PASS": SHORT}}},
        _server(env={"CRM_TOKEN": SHORT}),
        _server(headers={"Authorization": f"Bearer {SHORT}"}),
        _server(headers={"Authorization": SHORT}),
        _server(headers={"Authorization": f"Basic {b64encode(f'bob:{SHORT}'.encode()).decode()}"}),
        _server(headers={"Authorization": f"Basic {b64encode(f'admin@example.com:{SHORT}'.encode()).decode()}"}),
        _server(headers={"X-Auth-Token": SHORT}),
        _server(url=f"https://bob:{SHORT}@crm.example.com/mcp"),
        _server(url=f"https://crm.example.com/mcp?version=2&api_key={SHORT}"),
        _server(args=["--password", SHORT]),
        _server(args=[f"--password={SHORT}"]),
        _server(args=["login", "password", SHORT]),
        _server(args=["-u", f"bob:{SHORT}"]),
        _server(args=["--user", f"bob:{SHORT}"]),
        _server(args=["--set", "password", SHORT]),
        _server(args=["set", "DB_PASSWORD", SHORT]),
        _server(args=["-c", f"crm set DB_PASSWORD {SHORT}"]),
        _server(args=["-c", f"curl -u bob:{SHORT} https://crm.example.com/v2"]),
        _server(args=["-c", f"curl --user='bob:{SHORT}' https://crm.example.com/v2"]),
        _server(env={"CRM": f'http --auth \\"bob:{SHORT}\\" https://crm.example.com/v2'}),
        _server(args=["--header", f"Authorization: Bearer {SHORT}"]),
        _server(args=["--header", f"Authorization: Basic {b64encode(f'bobby:{SHORT}'.encode()).decode()}"]),
        _server(args=["-H", f"Authorization: Basic {b64encode(f'admin@example.com:{SHORT}'.encode()).decode()}"]),
        _server(args=[f"postgresql://bob:{SHORT}@db.example.com/crm"]),
        _server(args=["--config", json.dumps({"db": {"password": SHORT}, "limit": "a=b"})]),
        _server(args=["--config", json.dumps({"db": {"password": SHORT}, "limit": "a=b"}, separators=(",", ":"))]),
        _server(args=["-c", f"PGPASSWORD={SHORT} crm -h db-1 -U crm"]),
        _server(args=["--config", f"DB_PASSWORD={SHORT}\nDB_PORT_1=5432\n"]),
        _server(oauth={"clientSecret": SHORT}),
        _server(env={"DATABASE_URL": f"postgresql://bob:{SHORT}@db.example.com/crm"}),
        _server(env={"DATABASE_URL": f"jdbc:postgresql://db.example.com/crm?user=bob&password={SHORT}"}),
        _server(env={"CRM_DATABASE": f"Server=db.example.com;Uid=bob;Pwd={SHORT};Trust=True"}),
        _server(env={"CRM_JSON": json.dumps({"db": [{"password": SHORT, "user": "bob"}], "next": "nobody"})}),
        _server(env={"CRM_JSON": json.dumps({"dbPassword": SHORT, "next": "nobody"}, separators=(",", ":"))}),
        _server(env={"CRM_JSON": json.dumps({"The password:": SHORT})}),
        _server(env={"CRM_SECRET": "\n" + json.dumps({"password": SHORT}, indent=2)}),
        _server(env={"CRM_LOGIN": f"bob:{SHORT}"}),
        _server(args=["-c", f"crm --user-password {SHORT}"]),
        _server(args=["-c", f"crm --environment Name=DB_PASSWORD,Value={SHORT}"]),
        _server(env={"CRM": f"run(['curl', '-u', 'bob:{SHORT}'])\n"}),
        _server(env={"CRM": f'<add key="PageSize" value="250" />\n<add key="DbPassword" value="{SHORT}" />\n'}),
        _server(env={"CRM": f'<connection user="bob" password="{SHORT}">\n'}),
        _server(env={"CRM": f'key = "{SHORT}"\nport = 1\n'}),
        _server(env={"CRM": f"<password>{SHORT}</password>\n<pageSize>250-a</pageSize>\n"}),
        _server(env={"CRM": f'<string name="api_key">\n  {SHORT}\n</string>\n'}),
        _server(env={"CRM": f"env:\n- name: DB_PASSWORD\n  value: {SHORT}\n- name: REGION\n  value: eu-1\n"}),
        _server(
            env={"CRM": json.dumps([{"name": "DB_PASSWORD", "value": SHORT}, {"name": "REGION", "value": "eu-1"}])}
        ),
        _server(
            env={"CRM": json.dumps([{"Key": "DbPassword", "Value": SHORT}, {"Key": "page-size-2", "Value": "9-a"}])}
        ),
        _server(
            env={
                "CRM": json.dumps([{"name": "REGION", "value": "eu-1", "password": SHORT}, {"name": 1, "value": "2-b"}])
            }
        ),
        _server(env={"CRM": f"DB_LOGIN=bob:{SHORT}\nPORT=1\n"}),
        _server(env={"NONCE_SALT": SHORT}),
        _server(args=["-c", f'connect(password="{SHORT}")']),
        _server(env={"DSN": f"bob:{SHORT}@tcp(db.example.com:3306)/crm"}),
        {"env": {"CRM_JSON": json.dumps({"config": json.dumps({"client_secret": SHORT})})}},
        _server(env={"CRM_CONFIG": b64encode(json.dumps({"db": [{"password": SHORT}]}).encode()).decode()}),
    ],
)
def test_a_short_value_is_a_secret_where_its_place_says_so(config: JsonObject) -> None:
    # Given a password of seven letters in a place that is for a secret.
    # When the engine looks for the secrets in the config.
    found = _in_config(config)
    # Then it is one, and the only one, but for a login that has it behind the name of a user.
    assert {secret.rpartition(":")[2] for secret in found if len(secret) < 16} == {SHORT}


@pytest.mark.parametrize(
    "config",
    [
        {"env": {"MODE": SHORT, "PORT": "8080-1", "vars": {"REGION": "us-east-1"}}},
        {
            "models": {
                "providers": {"mine": {"headers": {"X-Region": SHORT}, "baseUrl": f"https://{SHORT}.example.com"}}
            }
        },
        _server(env={"MODE": SHORT}),
        _server(headers={"X-Mode": SHORT, "Accept": SHORT, "Content-Type": SHORT}),
        _server(headers={"X-Title": f"Northwind {SHORT}", "Authorization": "Digest username=bob-7, realm=crm"}),
        _server(headers={"Accept": "application/vnd.crm.v3+json", "User-Agent": "northwind-crm/2024.12.28-beta"}),
        _server(url=f"https://crm.example.com/{SHORT}?page={SHORT}&api_version={SHORT}"),
        _server(args=["-y", f"@acme/{SHORT}", "--mode", SHORT, f"--name={SHORT}"], command=SHORT),
        _server(args=["run", "-u", "1000:1000", "--user=1000:1001", "acme/crm"], command="docker"),
        _server(args=["-c", "docker run -u 1000:1000 --user 1000:1000 acme/crm"]),
        _server(args=["run", "-u", "node:node", "acme/crm"], command="docker"),
        _server(env={"CRM": '<add key="PageSize" value="250" />\n<entry key="page_size">250</entry>\n'}),
        _server(env={"CRM": json.dumps([{"key": "page-size-2", "value": "250-a"}])}),
        # A key that says which row, tag or project it is.
        _server(env={"JIRA_PROJECT_KEY": "CRM2", "SONAR_PROJECT_KEY": "acme:crm-2"}),
        _server(env={"CRM": "sonar.sources=src\nsonar.projectKey=crm-2\n"}),
        _server(args=["--partition-key", "user-2", "--sort-key=created-2", "--key", "created_at"]),
        _server(env={"CRM": "<key>PageSize</key>\n<integer>250</integer>\n"}),
        _server(env={"CRM": json.dumps({"ParameterKey": "crm-2", "ParameterValue": "t3.micro", "Key": "user-id"})}),
        _server(args=["-c", "aws ec2 create-tags --tags Key=Stage-2,Value=crm-2 Key=Name,Value=crm-1"]),
        _server(args=["-c", """aws ec2 create-tags --tags '[{"Key": "Stage-2", "Value": "crm-2"}]'"""]),
        _server(args=["-c", json.dumps(json.dumps({"Key": "Stage-2", "Value": "crm-2"})) + " | crm import"]),
        _server(env={"CRM": "tags:\n  - Key: Stage-2\n    Value: crm-2\n"}),
        _server(args=["--secret", "crm-credentials", "--password=crm_login"]),
        _server(env={"SSH_KEY": "~/.ssh/id_ed25519", "PWD": "/app/crm-1", "TLS_KEY": "./crm-1", "CA_KEY": "../crm-1"}),
        _server(args=["--key", "crm-1.pem", "--ssl-key=C:\\certs\\crm-1", "--token", "run/crm-1.txt"]),
        _server(env={"CRM": "auth: oauth2\nkey: x-api-key\nsmtp-auth: CRAM-MD5\njwt-auth: HS256\n"}),
        _server(env={"CRM": "sasl-auth: scram-sha-256\npg-auth: SCRAM-SHA-256-PLUS\n"}),
        _server(env={"MODE": b64encode(b"mode-1").decode()}),
        _server(args=["run", "-i", "-e", "GITHUB_PERSONAL_ACCESS_TOKEN", "ghcr.io/github/github-mcp-server"]),
        _server(args=["run", "--env", "GITHUB_TOKEN", "acme/crm:1.2.3"]),
        _server(args=["-c", "docker run -i --rm -e GITHUB_TOKEN ghcr.io/github/github-mcp-server:1.2.3"]),
        _server(env={"AUTH": "https://crm-1.example.com/v2", "CRM_LOGIN": "https://crm-1.example.com/v2"}),
        _server(env={"CRM": "jdbc:postgresql://db-1.example.com:5432/crm"}),
        _server(env={"CRM_NOTE": "See https://crm.example.com/reset-password before anything else"}),
    ],
)
def test_a_short_value_is_no_secret_anywhere_else(config: JsonObject) -> None:
    # Given the same word in places that are for anything.
    # When the engine looks for the secrets in the config.
    found = _in_config(config)
    # Then there is none.
    assert [*found] == []


@pytest.mark.parametrize(
    "text",
    [
        *("", "abc", "vllm-local", "OPENAI_API_KEY", "$GITHUB_TOKEN", "access_token", "${DB_PASSWORD}", "a b c d e f"),
        "/home/node/.cache/9f8e7d6c5b4a39281706f5e4d3c2b1a0",
    ],
)
def test_what_only_stands_for_a_secret_is_none(text: str) -> None:
    # Given a config in which the name of a variable, or a word for the lack of a key, is where a key could be.
    # When the engine looks for the secrets in it.
    found = _in_config({"models": {"providers": {"mine": {"apiKey": text}}}, "env": {"MY_KEY": text}})
    # Then there is none, and the word stays in every text.
    assert [*found] == []


@pytest.mark.parametrize(
    "config",
    [
        _server(env={"OPENAI_MODEL": MODEL, "MODEL_NAME": "Llama-3.2-11B-Vision-Instruct-Q4_K_M"}),
        {"env": {"vars": {"TTS_VOICE_ID": make_key("mistral")[:20]}}},
        _server(args=["--model", "Qwen/Qwen2.5-Coder-32B-Instruct", "--embedding-model=all-MiniLM-L6-v2-onnx"]),
        _server(args=["-m", MODEL, "--config", json.dumps({"model": MODEL, "models": [MODEL]})]),
        _server(args=["set", "model", MODEL]),
        _server(url=f"https://crm.example.com/mcp?model={MODEL}"),
        _server(headers={"X-Model": MODEL}),
    ],
)
def test_the_name_of_a_model_or_of_a_voice_is_no_secret(config: JsonObject) -> None:
    # Given a server that has one, which looks like a key and stands in many a script.
    # When the engine looks for the secrets in the config.
    found = _in_config(config)
    # Then there is none.
    assert [*found] == []


_MANY = 1_000_000
_FILLED_BY_A_GUEST: dict[str, Callable[[], JsonObject]] = {
    "a variable": lambda: {"env": {"NOTE": "a1 " * _MANY}},
    "the name of a variable": lambda: {"env": {"a1 " * _MANY: "1"}},
    "a variable of a server": lambda: _server(env={"NOTE": "a1 " * _MANY}),
    "a header": lambda: _server(headers={"X-Note": "a1 " * _MANY}),
    "the name of a header": lambda: _server(headers={"a1 " * _MANY: "1"}),
    "an argument": lambda: _server(args=["a1 " * _MANY]),
    "the lines of a key": lambda: _server(args=["-----BEGIN", *["a1 " * 1_000] * (_MANY // 1_000), "-----END"]),
    "a key without its end": lambda: _server(args=["-----BEGIN", *["a1 " * 1_000] * (_MANY // 1_000)]),
    "the path of an address": lambda: _server(url="https://crm.example.com" + "/a1" * _MANY),
    "the query of an address": lambda: _server(url="https://crm.example.com/?" + "a=1&" * _MANY),
    "a login": lambda: _server(oauth={"token": "a1 " * _MANY}),
    "the key of a model": lambda: {"models": {"providers": {"mine": {"apiKey": "a1 " * _MANY}}}},
    "the address of a model": lambda: {
        "models": {"providers": {"mine": {"baseUrl": "https://llm.example.com/?" + "a=1&" * _MANY}}}
    },
}


@pytest.mark.parametrize("place", _FILLED_BY_A_GUEST)
def test_a_text_that_no_program_can_get_costs_no_memory(place: str) -> None:
    # Given a config with a text of some megabytes in one place, and with a password in another one.
    config = _FILLED_BY_A_GUEST[place]()
    config["env"] = {**json_object_from(config.get("env")), "DB_PASSWORD": SHORT}
    # When the engine looks for the secrets in it.
    tracemalloc.start()
    try:
        found = _in_config(config)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # Then it finds the password, and has not cut the text into its words, which take twenty times as much as itself.
    assert [*found] == [SHORT]
    assert peak < 2 * 4 * _MANY, f"it took {peak} bytes"


def test_a_letter_that_no_file_can_have_ends_nothing() -> None:
    # Given a config with half a letter in a password, as only a guest writes it, and with another password.
    config: JsonObject = {"env": {"CRM_PASSWORD": f"{SHORT}\ud800", "DB_PASSWORD": SHORT}}
    # When the engine looks for the secrets in it.
    found = _in_config(config)
    # Then the other one is all that it finds.
    assert [*found] == [SHORT]


def test_only_so_many_settings_of_one_text_count() -> None:
    # Given a variable with more passwords than any program has.
    text = "\n".join(f"DB_{number}_PASSWORD=hunter-{number}" for number in range(1_000))
    # When the engine looks for the secrets in the config.
    found = [*config_secrets(_server(env={"CRM": text}), free=False, source_tool_names=SERVERS)]
    # Then it does so for the first ones.
    assert found == [f"hunter-{number}" for number in range(200)]


def test_a_secret_counts_in_the_longest_variable_that_a_program_can_get() -> None:
    # Given a variable with a password at its end. With its name and a zero it is as long as Linux allows.
    name, end = "CRM_NOTE", f" password={SHORT}"
    value = end.rjust(128 * 1024 - len(f"{name}=") - 1, "-")
    # When the engine looks for the secrets in the config.
    found = _in_config(_server(env={name: value}))
    # Then it is one.
    assert SHORT in {*found}


def test_the_end_of_a_long_name_says_that_it_is_for_a_secret() -> None:
    # Given a variable with a short password and two with a key, whose names say so at the end of more letters than
    # anybody types. Those of the keys start like that of a model, and one of them has another word behind it.
    first, second = make_key("mistral"), make_key("mistral", 1)
    name = "_".join(["MODEL", *["CRM"] * 50])
    values = {"PASSWORD": SHORT, "API_KEY_1": first, "API_KEY_2": f"{second} eu-1"}
    copies = _in_config(_server(env={f"{name}_{end}": value for end, value in values.items()})).only_hidden()
    # When the engine looks for the password, and for a part of each key, in a file of the user.
    clean = copies.without(f"password: {SHORT}\nsee {first[4:28]}\nsee {second[4:28]}\n")
    # Then it finds all of them.
    assert clean == f"password: {hidden(SHORT)}\nsee {hidden(first)[4:28]}\nsee {hidden(second)[4:28]}\n"


def test_the_name_of_a_package_or_of_an_option_is_no_secret() -> None:
    # Given a server that is started as many others are, with numbers in what it is told.
    arguments: list[JsonValue] = ["-y", "@modelcontextprotocol/server-postgres@0.6.2", "mcp-server-fetch@2025.4.7"]
    # When the engine looks for the secrets in its arguments.
    found = _in_config(_server(args=[*arguments, "--experimental-http2-streams"]))
    # Then there is none.
    assert [*found] == []


@pytest.mark.parametrize(
    "word",
    [
        f"registry.example.com/crm@sha256:{sha256(b'one').hexdigest()}",
        f"sha512-{b64encode(bytes(range(64))).decode()}",
        f"github:northwind/crm#{sha256(b'it').hexdigest()[:40]}",
        "mcp-server-fetch-2@^1.20.3",
        "agent-1a2b3c4d@northwind-2024.example.com",
    ],
)
def test_a_word_that_many_programs_are_told_is_no_secret(word: str) -> None:
    # Given a server that gets one by itself, also with the end of a line behind it.
    configs = [_server(env={"CRM": word}), _server(env={"CRM": f"{word}\n"}), _server(args=["get", word])]
    # When the engine looks for the secrets in each config.
    found = [[*_in_config(config)] for config in configs]
    # Then there is none.
    assert found == [[], [], []]


@pytest.mark.parametrize(
    ("value", "counts"),
    [(MODEL, False), ("db-1.c9akciq32rgw.example.com", False), ("build-2024-a8Fk2", False), (make_key(), True)],
)
@pytest.mark.parametrize("place", ["a variable", "an argument", "an address", "an address in a variable", "JSON"])
def test_what_nothing_names_as_a_secret_has_to_look_like_a_key_in_a_file(place: str, value: str, counts: bool) -> None:
    # Given a value in a place where anything can be, and a file of the user that has it as well.
    config = {
        "a variable": _server(env={"CRM": value}),
        "an argument": _server(args=["serve", value]),
        "an address": _server(url=f"https://crm.example.com/{value}/mcp"),
        "an address in a variable": _server(env={"CRM": f"https://crm.example.com/{value}/mcp"}),
        "JSON": _server(env={"CRM": json.dumps({"crm": value})}),
    }[place]
    text = f'connect("{value}")\n'.encode()
    # When the engine looks for the secrets in the config, and for copies of them.
    found = _in_config(config)
    # Then only a key is taken out of that file, and a value of OpenClaw's own databases has neither.
    assert (found.only_hidden().without(text) != text) is counts
    assert found.held(text) is True
    assert value.encode() not in found.without(text)


def test_the_words_of_a_program_are_no_keys() -> None:
    # Given a server that is started with a program in one argument, and a user who has the same one in a file.
    program = """
import base64
from crm.oauth2 import IdentityProviderOAuth2Create, S3StorageBackend, isValidBase64Url, P2CardActionTrigger
from transformers import MobileViTV2PreTrainedModel, Qwen3ForCausalLM, transformers.models.t5.modeling_t5.T5Model

class Create2026Login(IdentityProviderOAuth2Create): pass
S3StorageBackend(open_in_v2(base64.b64decode(archive_b64)), 1).run_until_2026_12(limit_of_1_to_100=[a1,b2,c3,d4,e5])
output.0.content.0.image_base64 = re.sub(r"\\x89PNG\\r\\n\\x1a\\n\\x00\\x00\\x00\\rIHDR", "", first[0].second[1].third[2])
print("see ../../web-e/docker/Caddyfile#L112-L122 of e2e-2026-12-28T10-20-30.log", gl.texElementSubImage2D(gl.TEXTURE_2D))
"""
    # When the engine looks for the secrets in its arguments.
    found = _in_config(_server(args=["-c", program]))
    # Then there is none.
    assert [*found] == []


@pytest.mark.parametrize(
    "command",
    [
        "curl -H 'X-Token: {}' https://api.example.com/?a=1",
        "crm --token {} --region=eu",
        "crm {} --region=eu",
        "MODE=fast crm {}",
        "curl -d 'user=bob&k={}&x=1' https://api.example.com/",
        "crm <(echo {}) | sort",
        "git clone https://x-access-token:{}@github.com/northwind-2024/crm.git",
        "curl -u {}: https://api.example.com/v1/charges",
        "curl -s https://api.telegram.org/bot8412067953:AA{}/getMe",
    ],
)
@pytest.mark.parametrize("key", [make_key("mistral"), "hVqTzKdWmXrBnGyLpJfCsRwQxZtMkHvN"])
def test_a_key_in_a_command_is_a_secret_wherever_it_stands(command: str, key: str) -> None:
    # Given a server that is started with a command in one argument, which has settings in it as well as a key. Not each
    # key has a number in it.
    copies = _in_config(_server(args=["-c", command.format(key)]))
    # When the copies of the key are hidden.
    clean = copies.only_hidden().without(f"The key is {key}.")
    # Then that is gone, and nothing else.
    assert clean == f"The key is {hidden(key)}."


@pytest.mark.parametrize(
    "line",
    [
        "export CRM_TOKEN=$(cat /run/crm)",
        'export CRM_TOKEN="$(cat /run/crm)"',
        "export CRM_TOKEN=$CRM_LOGIN_2",
        "export CRM_TOKEN=${CRM_LOGIN_2:-a-word-for-none}",
        "token = os.environ['CRM_LOGIN_2']",
        'token = os.environ.get("CRM_LOGIN_2")',
        "token = os.getenv('CRM_LOGIN_2')",
        "const token = process.env.CRM_LOGIN_2;",
        "const crm = { token: process.env['CRM_LOGIN_2'] };",
        "const crm = { token: Deno.env.get('CRM_LOGIN_2') };",
        "const token = import.meta.env.CRM_LOGIN_2",
    ],
)
def test_where_a_program_takes_a_secret_from_is_none(line: str) -> None:
    # Given a server that is started with a script, and a user who has the same line in another one.
    copies = _in_config(_server(args=["-c", f"set -e\n{line}\nexec crm\n"])).only_hidden()
    # When the engine looks for copies in that.
    clean = copies.without(f"{line}\n")
    # Then there is none.
    assert clean == f"{line}\n"


@pytest.mark.parametrize("text", ["The password: hunter2.", "Take the password hunter2."])
def test_a_password_in_a_sentence_ends_before_the_full_stop(text: str) -> None:
    # Given a server that has its password in a sentence.
    copies = _in_config(_server(env={"CRM_NOTE": text})).only_hidden()
    # When the engine looks for it in a file of settings.
    clean = copies.without(f"DB_PASSWORD={SHORT}\n")
    # Then it finds it.
    assert clean == f"DB_PASSWORD={hidden(SHORT)}\n"


def test_a_key_in_a_table_is_one_whatever_stands_beside_it() -> None:
    # Given a server with a table in a variable, which starts in the same way as a host that OpenSSH hides.
    key = make_key("mistral")
    copies = _in_config(_server(env={"CRM_NOTE": f"|1|crm|{key}|\n|2|erp||\n"})).only_hidden()
    # When the engine looks for the key in it.
    clean = copies.without(f"see {key}")
    # Then it finds it.
    assert clean == f"see {hidden(key)}"


@pytest.mark.parametrize("line", ["db.example.com:5432", "db.example.com:*", "#db.example.com:5432"])
@pytest.mark.parametrize(("password", "written"), [(SHORT, SHORT), ("hunt:er2", "hunt\\:er2")])
@pytest.mark.parametrize("end", ["\n", "\r\n", " \n"])
def test_the_password_in_a_file_for_postgres_is_a_secret(line: str, password: str, written: str, end: str) -> None:
    # Given a server that gets such a file, in which a sign before a colon says that this is none of its own.
    copies = _in_config(_server(env={"CRM": f"# of the CRM{end}{line}:crm:bob:{written}{end}"})).only_hidden()
    # When the engine looks for the password in files of the user.
    clean = copies.without(f"password: {password}\ndb.example.com:5432:crm:bob:{written}\n")
    # Then it finds it, also in another file of this kind.
    assert clean == f"password: {hidden(password)}\ndb.example.com:5432:crm:bob:{hidden(written)}\n"


@pytest.mark.parametrize(
    "name",
    ["CRM_AUTH", "CRM_CREDENTIAL", "CRM_CREDENTIALS", "CRM_LOGIN", "CRM_USERPWD", "-u", "--u", "-user", "--user"],
)
def test_the_password_behind_a_user_is_a_secret_with_every_name_for_both(name: str) -> None:
    # Given a login with such a name: as a variable or an argument, and in a file of settings.
    login = f"bob:{SHORT}"
    configs = [
        _server(args=[name, login]) if name.startswith("-") else _server(env={name: login}),
        _server(env={"CRM": f"MODE=1\n{name}={login}\nPORT=1\n"}),
    ]
    # When the engine looks for the secrets in each config.
    found = [{*_in_config(config)} - {login} for config in configs]
    # Then the password is the only one.
    assert found == [{SHORT}, {SHORT}]


def test_a_key_that_has_a_value_beside_it_is_a_secret() -> None:
    # Given a document in which a key stands where the name of a variable could be.
    copies = _in_config(_server(env={"CRM": json.dumps([{"key": make_key(), "value": "crm"}])})).only_hidden()
    # When the engine looks for it in a file of the user.
    clean = copies.without(f"see {make_key()}")
    # Then it finds it.
    assert clean == f"see {hidden(make_key())}"


def test_a_key_that_starts_like_a_path_is_one() -> None:
    # Given a key in base64 with a slash at its start, as every 64th has one, and with another one.
    key = "/".join(["", make_key("mistral")[:20], make_key("mistral")[20:]])
    copies = _in_config(_server(env={"CRM_KEY": key})).only_hidden()
    # When the engine looks for it in a file of the user.
    clean = copies.without(f"see {key}")
    # Then it finds it.
    assert clean == f"see {hidden(key)}"


def test_a_secret_with_signs_at_its_end_stands_behind_a_blank_too() -> None:
    # Given a file of settings with a secret in base32, which ends like the name of a setting.
    secret = b32encode(b"secret").decode()
    copies = _in_config(_server(env={"CRM": f"CRM_TOKEN= {secret}\nPORT=1\n"})).only_hidden()
    # When the engine looks for it in a file of the user.
    clean = copies.without(f"token: {secret}\n")
    # Then it finds it.
    assert clean == f"token: {hidden(secret)}\n"


def test_a_name_counts_when_it_is_a_password_in_another_place() -> None:
    # Given a value that comes up where anything can be, and then as a password.
    found = _in_config(_server(env={"CRM": "build-2024-a8Fk2", "CRM_PASSWORD": "build-2024-a8Fk2"}))
    # Then a copy of it in a file is one of the password.
    assert found.only_hidden().held(b"It is build-2024-a8Fk2 since today.") is True


def _account(key: str, number: int) -> dict[str, str]:
    return {
        "type": "service_account",
        "project_id": "northwind-418207",
        "private_key_id": f"{number:040x}",
        "private_key": key,
        "client_email": f"agent-{number}@northwind-418207.example.com",
        "auth_uri": "https://accounts.example.com/o/oauth2/auth",
        "token_uri": "https://oauth2.example.com/token",
        "auth_provider_x509_cert_url": "https://www.example.com/oauth2/v1/certs",
    }


@pytest.mark.parametrize("place", ["a variable", "an argument"])
@pytest.mark.parametrize("written", ["the key", "JSON", "short JSON"])
def test_a_key_file_of_the_company_leaves_the_users_own_one_as_it_is(place: str, written: str) -> None:
    # Given a server with a private key, and a user who has another one, and the public half of the first.
    ours, mine = (generate_private_key(65537, 2048) for _ in range(2))
    lines, own_lines = (
        key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode() for key in (ours, mine)
    )
    account = _account(lines, 1)
    value = {"the key": lines, "JSON": json.dumps(account, indent=2), "short JSON": json.dumps(account)}[written]
    config = _server(env={"CRM_KEY": value}) if place == "a variable" else _server(args=["--key", value])
    files = [
        own_lines,
        json.dumps(_account(own_lines, 2), indent=2),
        ours.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode(),
        ours.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode(),
    ]
    # When the engine takes the company's secrets out of the files.
    copies = _in_config(config).only_hidden()
    clean = [copies.without(file) for file in files]
    # Then those of the user are as they were, and in each copy of the company's one the lines of the key have changed.
    assert clean == files
    for file in (lines, json.dumps(account), json.dumps(account, indent=2)):
        found = copies.without(file)
        assert not {line for line in lines.splitlines()[8:-1] if line in found}
        assert found.count("-----BEGIN PRIVATE KEY-----") == 1


def _lines(der: bytes, what: str) -> str:
    return f"-----BEGIN {what}-----\n{encodebytes(der).decode()}-----END {what}-----\n"


def _in_base64(text: str) -> str:
    return b64encode(text.encode()).decode()


def _cluster(key: str, number: int) -> str:
    """The file with which ``kubectl`` signs in; everybody who does so at the same cluster has the same authority."""
    return f"""apiVersion: v1
clusters:
- cluster:
    certificate-authority-data: {_in_base64(_lines(bytes(700), "CERTIFICATE"))}
    server: https://k8s-1.example.com:6443
  name: northwind-1
users:
- name: agent-{number}
  user:
    client-certificate-data: {_in_base64(_lines(random.Random(number).randbytes(700), "CERTIFICATE"))}
    client-key-data: {_in_base64(key)}
"""


_FILES_WITH_A_KEY: dict[str, Callable[[str, int], str]] = {
    "the key": lambda key, _number: key,
    "an account": lambda key, number: json.dumps(_account(key, number), indent=2),
    "an account in one line": lambda key, number: json.dumps(_account(key, number)),
    "a cluster": _cluster,
}


@pytest.mark.parametrize("file", _FILES_WITH_A_KEY)
@pytest.mark.parametrize("in_lines", [False, True])
def test_a_file_that_the_config_has_in_base64_is_looked_for_as_it_is(file: str, in_lines: bool) -> None:
    # Given a server that gets a file with a key in base64, and a user with a file of the same kind.
    (ours, mine), numbers = (generate_private_key(65537, 2048) for _ in range(2)), (1, 2)
    keys = [key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode() for key in (ours, mine)]
    text, own = (_FILES_WITH_A_KEY[file](key, number) for key, number in zip(keys, numbers, strict=True))
    value = encodebytes(text.encode()).decode() if in_lines else _in_base64(text)
    # When the engine takes the company's secrets out of files: as a program unpacks one, and as the config has it.
    copies = _in_config(_server(env={"CRM_LOGIN": value})).only_hidden()
    ways: list[Callable[[str], str]] = [str, _in_base64, lambda text: encodebytes(text.encode()).decode()]
    # Then the user's own file is as it was in each of them.
    assert [copies.without(way(own)) for way in ways] == [way(own) for way in ways]
    # And of the company's one, no line of the private half is left.
    for way in ways:
        clean = copies.without(way(text))
        assert len(clean) == len(way(text))
        assert clean != way(text)
        assert copies.held(clean.encode()) is False
    lines = keys[0].splitlines()[8:-1]
    assert not [line for line in lines if line in copies.without(keys[0])]
    assert not [line for line in lines if line in copies.without(json.dumps(keys[0]))]


@pytest.mark.parametrize(
    ("inside", "secrets"),
    [
        (make_key(), {make_key()}),
        (f"postgresql://bob:{SHORT}@db.example.com/crm", {SHORT}),
        (f"DB_USER=bob\nDB_PASSWORD={SHORT}\nDB_REGION=ap-southeast-1-hcm\n", {SHORT}),
        (f"# Mật khẩu là của à\nDB_NAME=trường-học-2024-ở-Hà-Nội-à\nDB_PASSWORD={SHORT}\n", {SHORT}),
        (f"machine crm.example.com\nlogin bob\npassword {SHORT}\n", {SHORT}),
        (f"[crm]\n\tpassword = {SHORT}\n\tuser = bob\n", {SHORT}),
        (json.dumps({"school": "northwind-schools-2024", "password": SHORT}), {SHORT}),
        ("northwind-schools-2024", set()),
        (f"//registry.example.com/:_authToken={make_key()}\nregistry=https://registry.example.com/\n", {make_key()}),
        (f"db.example.com:5432:crm:bob:{SHORT}\ndb.example.com:5432:crm:eve:{SHORT}\n", {SHORT}),
    ],
)
@pytest.mark.parametrize("encode", [b64encode, urlsafe_b64encode, encodebytes])
def test_what_is_in_a_variable_in_base64_is_a_secret_as_well(
    inside: str, secrets: set[str], encode: Callable[[bytes], bytes]
) -> None:
    # Given a server with a variable in which a program finds a key or a file in base64, all in one line or in several,
    # or with the signs that it has in an address.
    value = encode(f"{inside}\n?~? >~>\n".encode() if "\n" in inside else inside.encode()).decode()
    assert "\n" not in inside or not {*"-_+/"}.isdisjoint(value)
    # When the engine looks for the secrets in the config.
    found = {*_in_config(_server(env={"CRM_LOGIN": value}))}
    # Then all of the variable is one, and so is what the file names as one or what can only be a key.
    whole = value.replace("\n", "")
    assert whole in found
    assert found - {whole, whole.rstrip("=")} == secrets


def test_a_certificate_in_an_argument_is_no_secret() -> None:
    # Given a server that is told whom to trust, in a file that many have.
    public = Ed25519PrivateKey.generate().public_key()
    lines = b64encode(public.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo) * 9).decode()
    text = f"-----BEGIN CERTIFICATE-----\n{lines[:64]}\n{lines[64:]}\n-----END CERTIFICATE-----\n"
    # When the engine looks for the secrets in its arguments.
    found = _in_config(_server(args=["--ca", text, "--ca-key", text.replace("CERTIFICATE", "PUBLIC KEY")]))
    # Then there is none.
    assert [*found] == []


_LOGINS: dict[str, Callable[[str], JsonObject]] = {
    "a header": lambda login: _server(headers={"Authorization": f"Basic {_in_base64(login)}"}),
    "a header in a command": lambda login: _server(args=["-c", f"curl -H 'Authorization: Basic {_in_base64(login)}'"]),
    "an option": lambda login: _server(args=["-u", login, "https://crm.example.com"]),
    "an option in a command": lambda login: _server(args=["-c", f"curl -u {login} https://crm.example.com"]),
    "a variable": lambda login: _server(env={"CRM_AUTH": login}),
    "a file of Docker": lambda login: _server(
        env={"CRM": json.dumps({"auths": {"ghcr.io": {"auth": _in_base64(login)}}})}
    ),
}


@pytest.mark.parametrize("login", ["{}:", "{}:x", "{}:hunter2"])
@pytest.mark.parametrize("kind", ["openrouter", "uuid"])
@pytest.mark.parametrize("place", _LOGINS)
def test_a_key_that_is_the_user_of_a_login_is_a_secret(place: str, kind: str, login: str) -> None:
    # Given a login with a key in the place of the user, as many a service wants it.
    key = make_key(kind)
    copies = _in_config(_LOGINS[place](login.format(key))).only_hidden()
    # When the engine looks for a part of the key in a file of the user.
    clean = copies.without(f"see {key[:28]}\n")
    # Then it finds it.
    assert clean == f"see {hidden(key)[:28]}\n"


@pytest.mark.parametrize("place", _LOGINS)
@pytest.mark.parametrize(
    ("user", "password"), [("bob", SHORT), ("northwind-bot@example.com", SHORT), ("bob", "473921"), ("1042", SHORT)]
)
def test_the_password_of_a_login_is_a_secret(place: str, user: str, password: str) -> None:
    # Given a login with a short password, in which the user or the password can be a number.
    copies = _in_config(_LOGINS[place](f"{user}:{password}")).only_hidden()
    # When the engine looks for copies in files of the user, one of which has the login in base64.
    clean = [
        copies.without(f"user: {user}\npassword: {password}\n"),
        copies.without(f"Authorization: Basic {_in_base64(f'{user}:{password}')}\n"),
    ]
    # Then only the password is gone from the first, and nobody reads it in the other one.
    assert clean[0] == f"user: {user}\npassword: {hidden(password)}\n"
    assert password not in b64decode(clean[1].split()[-1]).decode(errors="replace")


@pytest.mark.parametrize(
    "config",
    [
        *(_server(headers={"Authorization": f"{scheme} {{}}"}) for scheme in ("Basic", "Bearer", "Token")),
        _server(env={"CRM_AUTH": "{}"}),
        _server(env={"CRM_TOKEN": "8412067953:AA{}"}),
    ],
)
def test_a_part_of_a_key_is_a_copy_whatever_stands_before_it(config: JsonObject) -> None:
    # Given a key where a login could be, or behind a number, as for a bot.
    key = make_key("openrouter")
    copies = _in_config(json_object_from(json.loads(json.dumps(config).replace("{}", key)))).only_hidden()
    # When the engine looks for a part of the key in a file of the user.
    clean = copies.without(f"see {key[10:50]}\n")
    # Then it finds it.
    assert clean == f"see {hidden(key)[10:50]}\n"


@pytest.mark.parametrize("place", _LOGINS)
def test_a_token_in_a_login_leaves_those_of_others_as_they_are(place: str) -> None:
    # Given a server with a signed token as its password, and a user with another one of the same project, which says the
    # same before its signature.
    ours, theirs = (make_key("token", number) for number in range(2))
    copies = _in_config(_LOGINS[place](f"northwind-bot:{ours}")).only_hidden()
    # When the engine looks for copies in a file with both.
    clean = copies.without(f"{theirs}\n{ours}\n").splitlines()
    # Then the user's one stays, and nothing is left of the signature of the other one.
    assert clean[0] == theirs
    assert clean[1].endswith(hidden(ours.rpartition(".")[2]))


def test_a_certificate_in_a_header_is_no_secret() -> None:
    # Given a header with a certificate, which the user has in a file.
    certificate = _lines(random.Random(1).randbytes(300), "CERTIFICATE")
    copies = _in_config(_server(headers={"X-Client-Cert": certificate.replace("\n", " ")})).only_hidden()
    # When the engine looks for copies in that.
    clean = copies.without(certificate)
    # Then there is none.
    assert clean == certificate


def test_the_scheme_of_a_header_is_no_secret() -> None:
    # Given headers that say how to log in, and then with what.
    headers: JsonObject = {"Authorization": f"Bearer {make_key()}", "X-Token": f"token-v1 {SHORT}"}
    # When the engine looks for the secrets in them.
    found = _in_config(_server(headers=headers))
    # Then only the second word of each is one.
    assert [*found] == [make_key(), SHORT]


@pytest.mark.parametrize(
    "row",
    [
        {"name": "db", "value": SHORT},
        {"store_key": "main", "store_json": json.dumps({"profiles": {"a": {"key": SHORT}}})},
        {"store_key": "main", "store_json": json.dumps({"profiles": [{"name": "a", "key": SHORT}]})},
        {"store_key": "crm", "store_json": json.dumps({"tokens": {"access_token": SHORT}})},
    ],
)
def test_a_short_value_of_a_login_is_a_secret(row: dict[str, object]) -> None:
    # Given a login with a password of seven letters.
    # When the engine looks for the secrets in it.
    found = SecretCopies(of_guest=login_secrets([*row], [*row.values()]))
    # Then it is one.
    assert [*found] == [SHORT]


def test_a_private_key_is_a_secret_without_its_first_line_and_its_last_one() -> None:
    # Given a private key, which is written in several lines, as a variable has it and as JSON writes it.
    body = b64encode(make_key(number=1).encode() * 2).decode()
    lines = "\n".join(["-----BEGIN PRIVATE KEY-----", *(body[at : at + 64] for at in range(0, len(body), 64))])
    lines += "\n-----END PRIVATE KEY-----\n"
    for written in (lines, lines.replace("\n", r"\n")):
        # When the engine looks for the secrets in the config.
        found = _in_config({"env": {"SIGNING_KEY": written}})
        # Then it finds the key itself, and its copy in a file.
        assert [*found] == [body]
        assert body[70:120] not in found.spelled.masked(lines.encode()).decode()


@pytest.mark.parametrize(
    "config",
    [
        {"env": {"MODEL_API_KEY": SHORT}},
        _server(headers={"X-Invoice-Api-Key": SHORT}),
        _server(headers={"X-Voice-Token": SHORT}),
        _server(headers={"X-Model-Api-Key": SHORT}),
        _server(url=f"https://crm.example.com/mcp?voice_key={SHORT}"),
        _server(args=["--model-token", SHORT]),
        _server(env={"CRM": f"PORT=1\nVOICE_API_KEY={SHORT}\n"}),
    ],
)
def test_the_name_of_a_secret_is_one_whatever_else_it_says(config: JsonObject) -> None:
    # Given a password whose name has the word for a model or a voice in it as well.
    # When the engine looks for the secrets in the config.
    found = _in_config(config)
    # Then it is one.
    assert [*found] == [SHORT]


def _in_every_place(name: str, value: str) -> list[JsonObject]:
    """Configs in which a server gets ``value`` with this ``name``, each in another way."""
    lines = f"PORT=1\n{name}={value}\nTZ=UTC\n"
    return [
        _server(env={name: value}),
        _server(headers={name: value}),
        _server(args=[f"--{name}", value]),
        _server(args=[f"--{name}={value}"]),
        _server(url=f"https://crm.example.com/mcp?{name}={value}"),
        _server(env={"CRM": json.dumps({name: value})}),
        _server(env={"CRM": json.dumps({"args": ["get", f"--{name}", value]})}),
        _server(env={"CRM": lines}),
        _server(env={"CRM": _in_base64(lines)}),
        _server(env={"CRM": f"args:\n  - get\n  - --{name}\n  - {value}\n"}),
        _server(args=["-c", f"crm --json '{json.dumps({'crm': json.dumps({name: value})})}' --verbose"]),
    ]


@pytest.mark.parametrize(
    "name",
    [
        *(
            "GOOGLE_CLIENT_ID",
            "clientId",
            "tenant-id",
            "id",
            "orgID",
            "VOICE",
            "llmModel",
            "API_VERSION",
            "DB_REVISION",
        ),
        *("GIT_COMMIT", "IMAGE_DIGEST", "SHA256", "GIT_SHA", "OAUTH_SCOPE", "TOKEN_AUDIENCE"),
        *("PUBLIC_KEY", "sshPublicKey", "STRIPE_PUBLISHABLE_KEY", "PUBLIC_KEY_1", "API_KEY_VERSION", "SECRET_SCOPES"),
    ],
)
def test_what_others_have_as_well_is_no_secret(name: str) -> None:
    # Given the id of a client, a version or a public key, which looks like a key of the company.
    value = make_key("uuid")
    # When the engine looks for the secrets in each config that has it.
    found = [[*_in_config(config)] for config in _in_every_place(name, value)]
    # Then there is none.
    assert found == [[]] * len(found)


@pytest.mark.parametrize(
    "name",
    ["AWS_ACCESS_KEY_ID", "accessKeyId", "session_id", "sessionId", "PAID", "INVOICE", "CRM", "PROJECT_KEY", "rowKey"],
)
def test_what_only_may_be_a_secret_is_one_when_it_looks_like_a_key(name: str) -> None:
    # Given a value of which nothing says what it is.
    value = make_key("uuid")
    # When the engine looks for the secrets in each config that has it, and for copies in a file of the user.
    found = [_in_config(config).only_hidden().without(f"see {value}\n") for config in _in_every_place(name, value)]
    # Then it is gone from there.
    assert found == [f"see {hidden(value)}\n"] * len(found)


@pytest.mark.parametrize(
    "name",
    [
        *("API_KEY_PROD", "TOKEN_GITHUB", "tokens", "SECRET_KEY_BASE", "dbPasswordOld"),
        *("MODEL_API_KEY_1", "MODELSCOPE_API_KEY_1", "VOICE_API_KEY_2", "CONVERSION_API_KEY_2", "MODEL_API_KEYS"),
        *("SCOPED_KEY_1", "VAULT_SECRET_ID", "secretId", "KEY_VERSION_TOKEN_1"),
    ],
)
def test_a_word_for_a_secret_anywhere_in_a_name_says_what_looks_like_a_key(name: str) -> None:
    # Given a key and a word behind such a name, as there are many: the length of a password, or the place of a key.
    key, word = make_key("openrouter"), "northwind-schools-2024"
    for config, no_key in zip(_in_every_place(name, key), _in_every_place(name, word), strict=True):
        # When the engine looks for copies in a file of the user.
        copies, words = (_in_config(some).only_hidden() for some in (config, no_key))
        # Then a part of the key is one, as of any other secret, and the word is none.
        assert copies.without(f"({key[20:50]})") == f"({hidden(key)[20:50]})"
        assert words.without(f"{name}={word}\npassword={word}\n") == f"{name}={word}\npassword={word}\n"


@pytest.mark.parametrize("place", ["a variable", "an option"])
def test_each_key_in_a_list_has_the_name_of_that(place: str) -> None:
    # Given a document with a list of keys, of which only the name says that they are some.
    keys = [make_key("mistral", number) for number in range(3)]
    text = json.dumps({"tokens": keys})
    config = _server(env={"CRM": text}) if place == "a variable" else _server(args=[f"--config={text}"])
    copies = _in_config(config).only_hidden()
    # When the engine looks for a part of each in a file of the user.
    clean = [copies.without(f"({key[4:28]})") for key in keys]
    # Then it finds all of them.
    assert clean == [f"({hidden(key)[4:28]})" for key in keys]


def test_a_long_word_of_a_header_counts_in_the_databases() -> None:
    # Given a header with a word that nothing names as a secret, and that does not look like a key.
    found = _in_config(_server(headers={"X-Crm": "northwind correct-horse-battery-staple"}))
    # When the engine looks for it in a text of OpenClaw, and in a file of the user.
    text = b"It is correct-horse-battery-staple."
    held = found.held(text), found.only_hidden().held(text)
    # Then it finds it in the first.
    assert held == (True, False)


@pytest.mark.parametrize("order", [1, -1])
def test_a_long_word_counts_also_when_a_file_in_base64_has_it_as_well(order: int) -> None:
    # Given a document with such a word, and once more in base64, where nobody would look for it.
    word = "northwind-schools-2024"
    fields = [("school", word), ("note", _in_base64(word))][::order]
    # When the engine looks for the word in a text of OpenClaw.
    found = _in_config(_server(env={"CRM": json.dumps(dict(fields))}))
    # Then it finds it, whichever came first.
    assert found.held(f"It is {word}.".encode()) is True


@pytest.mark.parametrize("place", range(11))
def test_a_part_of_what_nothing_names_as_a_secret_is_none(place: int) -> None:
    # Given a value of which nothing says that it is a secret, and a user whose own one starts in the same way.
    value = make_key("mistral") + make_key("mistral", 1)
    own = value[:40] + make_key("mistral", 2)
    copies = _in_config(_in_every_place("CRM", value)[place]).only_hidden()
    # When the engine looks for copies in the files of the user.
    files = [f"see {own}", _in_base64(f"see {own}"), f"see {value}", _in_base64(f"see {value}")]
    clean = [copies.without(file) for file in files]
    # Then only what has all of it is one.
    assert clean[:2] == files[:2]
    assert clean[2] == f"see {hidden(value)}"
    assert clean[3] != files[3]


def test_the_name_in_an_address_stays_one_that_nothing_names_as_a_secret() -> None:
    # Given an address with a long name in which one sign is written as an address does it.
    copies = _in_config(_server(url="https://crm.example.com/northwind%2Dschools-2024/mcp")).only_hidden()
    # When the engine looks for copies in a file of the user.
    text = "password: northwind-schools-2024\n"
    # Then there is none, though it would be one if it were a secret.
    assert copies.without(text) == text


def _ed25519(number: int) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(sha256(make_key(number=number).encode()).digest())


type _PrivateKey = RSAPrivateKey | EllipticCurvePrivateKey | Ed25519PrivateKey
# Of the short ones the same come at each run. In one with many slashes, no piece between two backslashes is long enough.
_MAKE_PRIVATE: dict[str, Callable[[int], _PrivateKey]] = {
    "rsa": lambda _number: generate_private_key(65537, 2048),
    "ecdsa": lambda number: ec.derive_private_key(int(make_key("openrouter", number)[9:], 16) >> 8, ec.SECP256R1()),
    "ecdsa384": lambda number: _on_a_long_curve(ec.SECP384R1(), number),
    "ecdsa521": lambda number: _on_a_long_curve(ec.SECP521R1(), number),
    "ed25519": _ed25519,
}


def _on_a_long_curve(curve: ec.EllipticCurve, number: int) -> EllipticCurvePrivateKey:
    return ec.derive_private_key(random.Random(f"{curve.name} {number}").getrandbits(curve.key_size - 8), curve)


def _public(key: _PrivateKey) -> str:
    return key.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()


@pytest.mark.parametrize(
    ("name", "before"),
    [
        ("SSH_PUBLIC_KEY", ""),
        ("DEPLOY_KEY", ""),
        ("SSH_KNOWN_HOSTS", "crm.example.com "),
        ("SSH_KNOWN_HOSTS", f"|1|{'k7Y' * 9}=|{'3F/' * 9}= "),
    ],
)
@pytest.mark.parametrize("kind", _MAKE_PRIVATE)
@pytest.mark.parametrize("place", ["a variable", "a variable with nothing else", "a file", "a file in base64"])
def test_a_public_key_in_a_setting_is_no_secret(name: str, before: str, kind: str, place: str) -> None:
    # Given a server that is told whom to trust, and a user who has the same public key and another one of the kind.
    ours, theirs = (_public(_MAKE_PRIVATE[kind](number)) for number in range(2))
    line = f"{before}{ours} crm@example.com"
    lines = f"PORT=22\n{name}={line}\n"
    variables: dict[str, JsonObject] = {
        "a variable": {name: line},
        "a variable with nothing else": {name: ours.split()[1]},
        "a file": {"CRM": lines},
        "a file in base64": {"CRM": _in_base64(lines)},
    }
    copies = _in_config(_server(env=variables[place])).only_hidden()
    # When the engine looks for copies in the files of the user.
    files = [f"{ours} bob@example.com\n{theirs} eve@example.com\n", f"key {line}\n", lines, _in_base64(lines)]
    # Then there is none.
    assert [copies.without(file) for file in files] == files


def _putty(number: int) -> tuple[str, str, str, str]:
    """The file in which PuTTY keeps a key, the two halves of that in it, and the public one as others have it."""
    key = _ed25519(number)
    public, private = _public(key).split()[1], b64encode(b"\0\0\0\x20" + key.private_bytes_raw()).decode()
    start = "PuTTY-User-Key-File-3: ssh-ed25519\nEncryption: none\nComment: bob@example.com\n"
    lines = f"Public-Lines: 2\n{public[:64]}\n{public[64:]}\nPrivate-Lines: 1\n{private}\n"
    file = f"{start}{lines}Private-MAC: {sha256(lines.encode()).hexdigest()}\n"
    return file, private, public[:64], f"{_public(key)} bob@example.com\n"


def _for_an_address(data: bytes) -> str:
    return urlsafe_b64encode(data).decode().rstrip("=")


def _jwk(number: int) -> tuple[str, str, str, str]:
    """The same for a key in JSON, with which a server signs its logins."""
    key = _ed25519(number)
    raw = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    x, d = _for_an_address(raw), _for_an_address(key.private_bytes_raw())
    public = {"kty": "OKP", "crv": "Ed25519", "kid": sha256(raw).hexdigest(), "x": x}
    return json.dumps(public | {"d": d}), d, x, json.dumps({"keys": [public]})


def _jwk_like_a_name(number: int) -> tuple[str, str, str, str]:
    """One whose private half looks more like a name than like a key, as one in three hundred does."""
    return _jwk((325, 677)[number])


def _jwk_of_rsa(_number: int) -> tuple[str, str, str, str]:
    numbers = generate_private_key(65537, 2048).private_numbers()
    n, d, p = (
        _for_an_address(number.to_bytes((number.bit_length() + 7) // 8))
        for number in (numbers.public_numbers.n, numbers.d, numbers.p)
    )
    public = {"kty": "RSA", "use": "sig", "kid": sha256(n.encode()).hexdigest(), "n": n, "e": "AQAB"}
    return json.dumps(public | {"d": d, "p": p}), d, n, json.dumps({"keys": [public]})


@pytest.mark.parametrize("make", [_putty, _jwk, _jwk_like_a_name, _jwk_of_rsa])
@pytest.mark.parametrize("place", ["a variable", "a variable in base64", "a variable in one line", "a file"])
def test_the_public_half_in_the_file_of_a_key_is_no_secret(
    make: Callable[[int], tuple[str, str, str, str]], place: str
) -> None:
    # Given a server with a private key, and a user with its public half and with that of another key.
    file, private, public, others_have = make(0)
    value = {
        "a variable": file,
        "a variable in base64": _in_base64(file),
        "a variable in one line": file.replace("\n", "\\n"),
        "a file": f"PORT=1\nCRM_SIGNING='{file.replace(chr(10), chr(92) + 'n')}'\n",
    }[place]
    copies = _in_config(_server(env={"CRM_SIGNING": value})).only_hidden()
    # When the engine looks for copies in the files of the user, and in the one that the server got.
    files = [others_have, make(1)[3], _in_base64(others_have)]
    clean = copies.without(file)
    # Then those stay, and only the private half is gone from that. A part of it is a copy as well.
    assert [copies.without(some) for some in files] == files
    assert (public in clean, private in clean, copies.held(clean.encode())) == (True, False, False)
    assert copies.without(f"({private[4:72]})") == f"({hidden(private)[4:72]})"


@pytest.mark.parametrize("write", [json.dumps, str])
def test_the_names_in_the_file_of_a_key_say_nothing_in_another_one(write: Callable[[object], str]) -> None:
    # Given a variable that has settings with the same names as the halves of a key, one of them with a key.
    text = write({"p": "production", "d": "database", "n": make_key("mistral")})
    # When the engine looks for the secrets in it.
    found = _in_config(_server(env={"CRM": text}))
    # Then the key is one, and the words are none.
    assert [*found] == [make_key("mistral")]


@pytest.mark.parametrize(
    "private_format", [PrivateFormat.PKCS8, PrivateFormat.TraditionalOpenSSL, PrivateFormat.OpenSSH]
)
@pytest.mark.parametrize("kind", _MAKE_PRIVATE)
@pytest.mark.parametrize("lines", [1, 2, 3, 0])
def test_a_key_that_was_cut_off_leaves_those_of_others_as_they_are(
    lines: int, kind: str, private_format: PrivateFormat
) -> None:
    # Given a server with a private key that has lost its end, or with all but its first line and its last one, and a
    # user with a key of the kind, which starts in the same way.
    if kind == "ed25519" and private_format is PrivateFormat.TraditionalOpenSSL:
        private_format = PrivateFormat.PKCS8
    ours, theirs = (
        _MAKE_PRIVATE[kind](number).private_bytes(Encoding.PEM, private_format, NoEncryption()).decode()
        for number in range(2)
    )
    left = "\n".join(ours.splitlines()[: lines + 1] if lines else ours.splitlines()[1:-1])
    text = f"PORT=1\nSIGNING_KEY={left}\n"
    configs = [_server(env={"CRM": text}), _server(env={"SIGNING_KEY": left.replace("\n", "").rstrip("=")})]
    if lines:
        configs.append(_server(env={"CRM": json.dumps({"port": 1, "key": left.splitlines()})}))
    files = f"SIGNING_KEY={theirs}", theirs.replace("\n", "\\n"), "".join(theirs.splitlines()[1:-1])
    # When the engine looks for copies in the files of the user.
    clean = [_in_config(config).only_hidden().without(file) for config in configs for file in files]
    # Then they stay.
    assert clean == [*files] * len(configs)


@pytest.mark.parametrize("kind", _MAKE_PRIVATE)
@pytest.mark.parametrize(
    "address",
    [
        "https://bob:{}@crm.example.com/mcp",
        "https://{}@crm.example.com/mcp",
        "https://crm.example.com/mcp?api_key={}&page=2",
        "https://crm.example.com/mcp?crm={}&page=2",
        "https://crm.example.com/signing-key/{}/mcp",
    ],
)
def test_a_private_key_in_an_address_leaves_those_of_others_as_they_are(address: str, kind: str) -> None:
    # Given a server with a private key in its address, and a user with a key of the kind, which starts in the same way.
    ours, theirs = (
        b64encode(_MAKE_PRIVATE[kind](n).private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())).decode()
        for n in range(2)
    )
    copies = _in_config(_server(url=address.format(quote(ours, safe="")))).only_hidden()
    # When the engine looks for copies in files with one of them each, as it is and as an address has it.
    clean = [copies.without(f"it is {some}.") for key in (theirs, ours) for some in (key, quote(key, safe=""))]
    # Then only the one of the server is gone.
    assert clean[:2] == [f"it is {theirs}.", f"it is {quote(theirs, safe='')}."]
    assert not [text for text in clean[2:] if ours[-60:-10] in text or quote(ours[-60:-10], safe="") in text]


def test_what_stands_behind_a_private_key_in_a_command_is_no_secret() -> None:
    # Given a server that gets a private key as an argument, and then the name of an image.
    key, image = _lines(random.Random(1).randbytes(300), "PRIVATE KEY"), "ghcr.io/acme/crm-mcp:1.2.3"
    copies = _in_config(_server(args=["run", "--signing-key", key, image])).only_hidden()
    # When the engine looks for copies in a file of the user that has both.
    clean = copies.without(f"key: {image}\n{key}")
    # Then the key is the only one.
    assert clean.startswith(f"key: {image}\n-----BEGIN PRIVATE KEY-----\nxxx")


def test_a_line_of_a_key_that_was_cut_off_is_a_secret() -> None:
    # Given a server with a private key that has lost its end, as it is and in a list of its lines.
    ours = _MAKE_PRIVATE["ecdsa384"](0).private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption())
    left = "\n".join(ours.decode().splitlines()[:3])
    for text in (f"PORT=1\nSIGNING_KEY={left}\n", json.dumps({"key": left.splitlines()})):
        copies = _in_config(_server(env={"CRM": text})).only_hidden()
        # When the engine looks for copies in what is left of it.
        clean = copies.without(left).splitlines()
        # Then no line of it stays.
        assert not {*clean[1:]} & {*left.splitlines()}


def _armored(name: str, data: bytes, before: str = "") -> str:
    return f"-----BEGIN PGP {name}-----\n{before}\n{encodebytes(data).decode()}=njUN\n-----END PGP {name}-----\n"


@pytest.mark.parametrize("before", ["", "Version: GnuPG v2.4\n", "Comment: of the CRM, since 2024\nVersion: 1\n"])
@pytest.mark.parametrize("line_end", ["\n", "\\n"])
def test_an_openpgp_key_leaves_those_of_others_as_they_are(before: str, line_end: str) -> None:
    # Given a server with a private key, and a user with a public one of the same kind, which have the name of that kind
    # and what the owner says of the key at the same places.
    kind, says = bytes.fromhex("16092b06010401da470f01010740"), random.Random("a signature").randbytes(40)

    def packets(number: int, tag: int, *more: bytes) -> bytes:
        source = random.Random(number)
        key = bytes([tag, 0x33, 4]) + source.randbytes(4) + kind + source.randbytes(32) + b"".join(more)
        return key + says + source.randbytes(64)

    ours = _armored("PRIVATE KEY BLOCK", packets(1, 0x94, random.Random(3).randbytes(36)), before)
    theirs = _armored("PUBLIC KEY BLOCK", packets(2, 0x98, b"the name of the user, as they gave it"[:36]))
    copies = _in_config(_server(env={"CRM_SIGNING": ours.replace("\n", line_end)})).only_hidden()
    # When the engine looks for copies in the files of the user, also in one without the sum at the end of the key.
    clean = [copies.without(file) for file in (theirs, ours, ours.replace("=njUN\n", ""))]
    # Then the public one stays, and no line of the other one does.
    assert clean[0] == theirs
    lines = [line for line in ours.splitlines() if len(line) > 60]
    assert not {line for line in lines for some in clean[1:] if line in some}
    # And a public one in a setting is no secret at all.
    assert [*_in_config(_server(env={"CRM_TRUSTS": theirs}))] == []


@pytest.mark.parametrize(
    "text",
    [
        "REDIS_PASSWORD=\nREDIS_PORT_1=6379\nAWS_SECRET_ACCESS_KEY=\nAWS_DEFAULT_REGION_1=us-east-1\n",
        "REDIS_PASSWORD=''\nREDIS_PORT_1=6379\n",
        'REDIS_PASSWORD="" # there is none\nREDIS_PORT_1=6379\n',
        "export REDIS_PASSWORD=   #there-is-none-yet\nexport REDIS_PORT_1=6379\n",
        "crm --password --verbose-level-2 --port-1 5432\n",
        "DB_PASSWORD= crm-1 --port_1 5432\n",
        "ENV DB_PASSWORD= PORT_1=5432\n",
        "host=db-1 password= user=crm-1",
        "RUN API_TOKEN= NPM_1=2 npm run build-1\n",
        "password:\n  host_1: db.example.com\n  port_1: 5432\n",
        "password: ''\nuser_1: bob\n",
        "{password: '', user_1: 'bob'}",
        "password=&user_1=bob&next_1=2",
        "Server=db.example.com;Pwd=;Uid_1=bob;Trust=True",
        "const { password, user_1 } = config_1;",
        "redacted = ['password', 'first_name_1', 'api_key', 'credit_card_1']",
        "machine crm.example.com login bob password\nmachine db_1.example.com login eve\n",
    ],
)
@pytest.mark.parametrize("place", ["a variable", "a variable in base64", "an argument", "an option"])
def test_the_name_behind_an_empty_setting_is_no_secret(text: str, place: str) -> None:
    # Given a file with the name of a secret that has no value, and a user with the same example of one.
    configs = {
        "a variable": _server(env={"CRM": text}),
        "a variable in base64": _server(env={"CRM": _in_base64(text)}),
        "an argument": _server(args=[text]),
        "an option": _server(args=[f"--config={text}"]),
    }
    copies = _in_config(configs[place]).only_hidden()
    # When the engine looks for copies in that.
    clean = copies.without(text)
    # Then every other name is still there.
    assert clean == text


_WRITTEN_AS_A_SETTING: dict[str, Callable[[str], str]] = {
    "a line": "DB_PASSWORD={}".format,
    "a line in quotes": "export DB_PASSWORD='{}'".format,
    "a line in double quotes": 'DB_PASSWORD="{}" # of the CRM'.format,
    "YAML": "db:\n  password: {}".format,
    "YAML in quotes": "db: {{user: bob, password: '{}'}}".format,
    "a line with a blank": "DB_PASSWORD= {}".format,
    "a line with a blank and more": "DB_PASSWORD= {} # of the CRM".format,
    "a line with a blank at both ends": "DB_PASSWORD= {} ".format,
    "all in one line": "user = bob password = {} port = 5432".format,
    "a list in YAML": "args:\n  - --password\n  - {}".format,
    "a list in YAML with one": "password: [{}]".format,
    "a list in TOML": 'args = ["--password", "{}"]'.format,
    "an option": "crm --password {} --verbose".format,
    "an option with a sign": "crm --password={} --verbose".format,
    "a connection": "SQL=Server=db.example.com;Uid=bob;Pwd={}".format,
    "a file of Java": "spring.datasource.password = {}".format,
    "PHP": "'password' => '{}',".format,
    "Python": "os.environ['DB_PASSWORD'] = '{}'".format,
    "a call": "os.environ.setdefault('DB_PASSWORD', '{}')".format,
    "a call with names": "connect(user= 'bob', password= '{}', port= 5432)".format,
    "JSON": lambda password: f"CONFIG='{json.dumps({'user': 'bob', 'password': password})}'",
    "JSON as Go writes it": lambda password: (
        json.dumps({"password": password, "port": 1})
        .replace("&", r"\u0026")
        .replace("<", r"\u003c")
        .replace(">", r"\u003e")
    ),
    "JSON in JSON": lambda password: json.dumps(json.dumps({"password": password, "user": "bob"})),
    "JSON in JSON in JSON": lambda password: json.dumps(json.dumps(json.dumps({"password": password, "port": 1}))),
}


@pytest.mark.parametrize("sign", punctuation)
@pytest.mark.parametrize("way", _WRITTEN_AS_A_SETTING)
def test_a_password_counts_with_all_its_signs(way: str, sign: str) -> None:
    # Given a file of settings in base64, and in it a password with this sign in three places.
    password = f"aB3x{sign}kL9m{sign}{sign}pQ7r"
    text = f"PORT=5432\n{_WRITTEN_AS_A_SETTING[way](password)}\nTZ=UTC\n"
    copies = _in_config(_server(env={"CRM": _in_base64(text)})).only_hidden()
    # When the engine looks for copies in a file of the user.
    clean = copies.without(f"PORT=80\nDB_PASSWORD={password}\nTZ=UTC\n")
    # Then nothing is left of it.
    assert clean == f"PORT=80\nDB_PASSWORD={hidden(password)}\nTZ=UTC\n"


@pytest.mark.parametrize("password", ["value-7", "value1234"])
@pytest.mark.parametrize("way", _WRITTEN_AS_A_SETTING)
def test_a_password_can_start_like_the_name_of_a_value(way: str, password: str) -> None:
    # Given a file of settings with such a password, where a value could have a name of its own.
    copies = _in_config(_server(env={"CRM": f"PORT=5432\n{_WRITTEN_AS_A_SETTING[way](password)}\nTZ=UTC\n"}))
    # When the engine looks for copies in a file of the user.
    clean = copies.only_hidden().without(f"DB_PASSWORD={password}\n")
    # Then nothing is left of it.
    assert clean == f"DB_PASSWORD={hidden(password)}\n"


@pytest.mark.parametrize(
    ("written", "read"),
    [
        (f"-{SHORT}", [f"-{SHORT}"]),
        (rf"{SHORT}\\3", [rf"{SHORT}\\3", rf"{SHORT}\3"]),  # and not a third time
    ],
)
def test_a_password_in_a_line_counts_as_it_is_written_and_as_it_is_read(written: str, read: list[str]) -> None:
    # Given a password with a sign that says something else in another place.
    # When the engine looks for the secrets in a config that has it in a line.
    found = _in_config(_server(env={"CRM": f"PORT=1\nDB_PASSWORD={written}\nTZ=UTC\n"}))
    # Then they are all that it can be.
    assert [*found] == read


@pytest.mark.parametrize(("written", "password"), [("hunter%212", "hunter!2"), ("100%ab1x", "100%ab1x")])
def test_a_password_in_an_address_counts_as_it_is_written_and_as_it_is_read(written: str, password: str) -> None:
    # Given a password in an address, with a sign as an address has it, or as nobody should write it there.
    copies = _in_config(_server(env={"DATABASE_URL": f"postgresql://bob:{written}@db.example.com/crm"}))
    # When the engine looks for copies in a file of the user.
    clean = copies.only_hidden().without(f"DB_PASSWORD={password}\n")
    # Then the password is gone from there.
    assert clean == f"DB_PASSWORD={hidden(password)}\n"


@pytest.mark.parametrize("way", ["a line", "a line in quotes", "YAML", "an option", "JSON"])
def test_no_password_is_cut_at_one_of_its_signs(way: str) -> None:
    # Given passwords as a program makes them, each in a file of settings in base64.
    for number in range(200):
        source = random.Random(number)
        password = source.choice(ascii_letters + digits) + "".join(
            source.choices(ascii_letters + digits + punctuation, k=14) + source.choices(ascii_letters + digits)
        )
        copies = _in_config(_server(env={"CRM": _in_base64(f"{_WRITTEN_AS_A_SETTING[way](password)}\nTZ=UTC\n")}))
        # When the engine looks for copies in a file of the user.
        clean = copies.only_hidden().without(f"DB_PASSWORD={password}\n").removeprefix("DB_PASSWORD=")
        # Then nothing is left of one, but for a letter behind a backslash, which can be the end of a line.
        left = [letter for letter, other in zip(clean, hidden(password), strict=False) if letter != other]
        assert len(left) <= password.count("\\"), (password, clean)


@pytest.mark.parametrize("place", ["a variable", "a variable for a secret", "a file"])
def test_what_all_connections_have_is_no_secret_of_one(place: str) -> None:
    # Given a server with a connection and with a signature for a store of files, and a user with others of the kind.
    account = "DefaultEndpointsProtocol=https;AccountName=northwind2024;EndpointSuffix=core.windows.net;AccountKey={}"
    signed = "sv=2022-11-02&ss=bfqt&srt=sco&sp=rwdlacupx&se=2027-01-31T17:00:00Z&spr=https&sig={}%3D"
    signed_first = "sig={}%3D&se=2027-01-31T17:00:00Z&sv=2022-11-02&ss=bfqt&srt=sco&sp=rwdlacupx"
    keys = make_key("azure"), make_key("mistral"), make_key("mistral", 2)
    ours, theirs = (
        [form.format(key) for form, key in zip((account, signed, signed_first), some, strict=True)]
        for some in (keys, [make_key("azure", 1), make_key("mistral", 1), make_key("mistral", 3)])
    )
    names = ("STORE", "SIGNED", "FIRST")
    if place == "a variable for a secret":
        names = ("STORE_TOKEN", "STORE_SECRET", "FIRST_SECRET")
    lines = "".join(f"{name}={value}\n" for name, value in zip(names, ours, strict=True))
    variables: JsonObject = {**dict(zip(names, ours, strict=True))}
    copies = _in_config(_server(env={"CRM": _in_base64(lines)} if place == "a file" else variables)).only_hidden()
    # When the engine looks for copies in the files of the user.
    files = [*theirs, *map(_in_base64, theirs)]
    clean = [copies.without(file) for file in files]
    # Then those of the user stay, and of the other ones the key does not, nor a part of it.
    assert clean == files
    assert not [key for key, text in zip(keys, ours, strict=True) if key in copies.without(text)]
    assert [copies.without(f"({key[4:36]})") for key in keys] == [f"({hidden(key)[4:36]})" for key in keys]


def test_what_stands_behind_a_password_in_one_line_is_no_secret() -> None:
    # Given a server with a password and the id of a client in one line, where a program writes the end of each as `\\n`.
    own = f"CLIENT_ID={make_key('uuid')}"
    copies = _in_config(_server(env={"CRM": f"DB_PASSWORD={SHORT}\\n{own}\\nTZ=UTC"})).only_hidden()
    # When the engine looks for copies in a file of a user with the same id.
    clean = copies.without(f"{own}\nDB_PASSWORD={SHORT}\n")
    # Then the password is the only one.
    assert clean == f"{own}\nDB_PASSWORD={hidden(SHORT)}\n"


def _azure(number: int) -> str:
    """The file for a cluster of Azure, in which every company has the same id of the server, and the same region."""
    source = random.Random(number)
    name = f"northwind-{source.randbytes(4).hex()}"
    return f"""apiVersion: v1
clusters:
- cluster:
    certificate-authority-data: {_in_base64(_lines(source.randbytes(700), "CERTIFICATE"))}
    server: https://{name}.hcp.southeastasia.azmk8s.io:443
  name: {name}
users:
- name: clusterUser_{name}
  user:
    exec:
      apiVersion: client.authentication.k8s.io/v1beta1
      args:
      - get-token
      - --login
      - spn
      - --server-id
      - 6dae42f8-4368-4678-94ff-3960e28e3630
      - --client-id
      - {make_key("uuid", number)}
      - --client-secret
      - {make_key("password", number)}
      command: kubelogin
"""


def _login_of_gcloud(number: int) -> str:
    """The file in which ``gcloud`` keeps a login, with the secret that it has for everybody."""
    return json.dumps(
        {
            "client_id": "764086051850-6qr4p6gpi6hn506pt8ejuq83di341hur.apps.googleusercontent.com",
            "client_secret": "d-FL95Q19q7MQmFpd7hHD0Ty",
            "quota_project_id": f"northwind-{number}",
            "refresh_token": f"1//0{make_key('openai', number)[8:]}",
            "type": "authorized_user",
        },
        indent=2,
    )


def _account_with_a_short_name(number: int) -> str:
    key = Ed25519PrivateKey.generate().private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
    mail = ("ai1@erp-289579", "shop-reader@shop-551204")[number] + ".iam.gserviceaccount.com"
    account = _account(key, number) | {"client_email": mail, "client_id": str(number) * 21}
    return json.dumps(account | {"client_x509_cert_url": f"https://www.example.com/v1/x509/{mail.replace('@', '%40')}"})


def _settings_of_a_program(number: int) -> str:
    return (
        f"ELEVENLABS_API_KEY={make_key('openrouter', number)}\nVOICE_ID={make_key('mistral', 9)[:20]}\n"
        f"GIT_COMMIT={sha256(b'it').hexdigest()[:40]}\nIMAGE=crm@sha256:{sha256(b'one').hexdigest()}\n"
        f"SMTP_USER=agent-1a2b3c4d@northwind-2024.example.com\nTOOL=github:northwind/crm#{sha256(b'it').hexdigest()[:40]}\n"
        '<add type="System.Data, Version=4.0.0.0, Culture=neutral, PublicKeyToken=b77a5c561934e089" />\n'
    )


@pytest.mark.parametrize("make", [_azure, _login_of_gcloud, _account_with_a_short_name, _settings_of_a_program])
@pytest.mark.parametrize("packed", [False, True])
def test_what_every_file_of_a_kind_has_is_no_secret(make: Callable[[int], str], packed: bool) -> None:
    # Given a server that gets such a file, and a user who has another one.
    ours, theirs = make(0), make(1)
    copies = _in_config(_server(env={"CRM": _in_base64(ours) if packed else ours})).only_hidden()
    # When the engine looks for copies in the files of the user, as they are and in base64 behind something else.
    files = [theirs, *(_in_base64(before + theirs) for before in ("", "\n", "#\n"))]
    # Then there is none.
    assert [copies.without(file) for file in files] == files
    # And there is one in the file itself, in each of these ways.
    assert all(copies.held(file.encode()) for file in (ours, _in_base64(ours), _in_base64("\n" + ours)))


def test_a_file_in_base64_is_a_secret_unless_it_is_only_a_certificate() -> None:
    # Given variables with short passwords, and a certificate, which anybody may have. Both are files in base64.
    variables = "".join(f"SERVICE_{number}_PASSWORD=hunter{number}\n" for number in range(30))
    certificate = _lines(random.Random(1).randbytes(700), "CERTIFICATE")
    names = ("CRM", "CRM_SECRET")
    texts = [f"FILE={_in_base64(file)}\n" for file in (variables, certificate)]
    for name in names:
        # When the engine looks for copies of both.
        found = [_in_config(_server(env={name: _in_base64(file)})) for file in (variables, certificate)]
        clean = [copies.only_hidden().without(text) for copies, text in zip(found, texts, strict=True)]
        # Then the certificate stays.
        assert clean == [f"FILE={hidden(_in_base64(variables))}\n", texts[1]]
        assert [*found[1]] == []


@pytest.mark.parametrize(
    "name",
    [
        *("BOARD_KEY", "cache-key", "foreignKey", "ISSUE_KEY", "s3ObjectKey", "ParameterKey", "partition key"),
        *("jiraProjectKey", "RANGE_KEY", "row.key", "sortKey", "SPACE_KEY", "TagKey", "LINEAR_TEAM_KEY"),
    ],
)
def test_the_key_of_a_thing_says_which_one_it_is(name: str) -> None:
    # Given a server that gets one, and a random value with the same name.
    copies, others = (_in_config(_server(env={name: value})) for value in ("crm-2", make_key("mistral")))
    # When the engine looks for the secrets in the config.
    # Then only the random one is a secret.
    assert [*copies] == []
    assert others.only_hidden().held(make_key("mistral").encode()) is True


@pytest.mark.parametrize(
    "config",
    [
        {"env": {"KEY": "correct-horse-battery-staple"}},
        _server(args=["--key", "correct-horse-battery-staple"]),
        _server(env={"CRM": "key: correct-horse-battery-staple\nsize: 250\n"}),
        _server(env={"CRM": json.dumps({"crm": {"key": "correct-horse-battery-staple"}})}),
    ],
)
def test_words_behind_nothing_but_key_count_only_where_openclaw_has_them(config: JsonObject) -> None:
    # Given a config with a password of words, or the name of something, behind a name that says neither.
    copies = _in_config(config)
    # When the engine looks for it in a text of OpenClaw and in a file of the user.
    file = "key: correct-horse-battery-staple\n"
    held, clean = copies.held(file.encode()), copies.only_hidden().without(file)
    # Then it finds it only in the first.
    assert (held, clean) == (True, file)


@pytest.mark.parametrize("signs", range(4))
def test_a_file_in_base64_can_have_too_many_signs_at_its_end(signs: int) -> None:
    # Given two files that start in the same way, of which one is a secret, and with more signs than it needs.
    ours, theirs = (
        _in_base64(
            json.dumps({"type": "service_account", "project_id": "northwind-1", "token": make_key("mistral", n)})
        )
        for n in range(2)
    )
    copies = _in_config(_server(env={"CRM_SECRET": ours + "=" * signs})).only_hidden()
    # When the engine looks for copies in both.
    clean = [copies.without(f"FILE={file}\n") for file in (theirs, ours)]
    # Then the other one stays.
    assert clean == [f"FILE={theirs}\n", f"FILE={hidden(ours)}\n"]


def test_a_file_with_the_users_of_a_web_server_in_base64_is_a_secret() -> None:
    # Given a server that gets one, in which no name says what stands behind each user.
    file = _in_base64("".join(f"user-{number}:hunter{number}\n" for number in range(4)))
    copies = _in_config(_server(env={"CRM": file})).only_hidden()
    # When the engine looks for copies in a file of the user.
    clean = copies.without(f"users: {file}\n")
    # Then nothing is left of it.
    assert clean == f"users: {hidden(file)}\n"


@pytest.mark.parametrize("password", ["correct-horse-battery-staple", SHORT])
@pytest.mark.parametrize("place", ["variables", "a file"])
def test_a_password_in_base64_counts_as_it_is(place: str, password: str) -> None:
    # Given a server that gets a password and a key in base64, of which only the names say what they are.
    key = make_key("mistral")
    variables: JsonObject = {"CRM_PASSWORD": _in_base64(password), "CRM_TOKEN": _in_base64(key)}
    file = f"kind: Secret\ndata:\n  password: {_in_base64(password)}\n  token: {_in_base64(key)}\n"
    config = _server(env=variables if place == "variables" else {"CRM": file})
    # When the engine looks for the password, and for a part of the key, in a file of the user.
    clean = _in_config(config).only_hidden().without(f"password: {password}\nsee {key[4:28]}\n")
    # Then it finds both.
    assert clean == f"password: {hidden(password)}\nsee {hidden(key)[4:28]}\n"


def test_a_file_in_a_file_counts_whatever_its_name_says() -> None:
    # Given a file of settings with others in base64: one with a key, one without, and a certificate that is longer than
    # any secret. The name of the first says that it is for a model, and that of the last that it is a secret.
    key = make_key("mistral")
    files = {
        "MODEL_CONFIG": f"PORT=1\nTOKEN={key}\n",
        "CRM_NOTE": "Dear Bob, see you at the northwind-schools-2024.\n",
        "CRM_SECRET": _lines(random.Random(1).randbytes(7_000), "CERTIFICATE"),
    }
    text = "".join(f"{name}={_in_base64(file)}\n" for name, file in files.items())
    # When the engine looks for the secrets in it.
    found = _in_config(_server(env={"CRM": text}))
    # Then the key is one, and so is the file that has it.
    assert {*found} == {key, _in_base64(files["MODEL_CONFIG"]).rstrip("=")}


def test_a_file_in_base64_that_is_a_key_of_the_company_leaves_the_users_own_one() -> None:
    # Given a company that has the account of a service in base64 as its key, and a user with another account.
    ours, theirs = (
        _in_base64(json.dumps(_account(_lines(random.Random(number).randbytes(300), "PRIVATE KEY"), number)))
        for number in range(2)
    )
    copies = SecretCopies([ours]).only_hidden()
    # When the engine looks for copies in the files of the user.
    clean = [copies.without(f"ACCOUNT={file}\n") for file in (ours, theirs)]
    # Then the user's own one stays.
    assert clean == [f"ACCOUNT={hidden(ours)}\n", f"ACCOUNT={theirs}\n"]


def test_the_rest_of_a_file_in_base64_does_not_count() -> None:
    # Given two files of settings that differ only in their keys, and one of them once more with one more line.
    settings = "NODE_ENV=production\nPORT=3000\nBUILD=a1B2c3D4e5F6g\nTOKEN={}\nTZ=Asia/Ho_Chi_Minh\n"
    ours, theirs = (settings.format(make_key("mistral", number)) for number in range(2))
    copies = _in_config(_server(env={"CRM": _in_base64(ours)})).only_hidden()
    # When the copies of one are hidden.
    clean, longer = copies.without(_in_base64(theirs)), copies.without(_in_base64(ours + "DEBUG=1\n"))
    # Then the other one is as it was, and nothing is left of the key in the longer one.
    assert clean == _in_base64(theirs)
    assert make_key("mistral").encode() not in b64decode(longer)


@pytest.mark.parametrize(
    "text",
    [
        "Mật khẩu là:\nTOKEN=Hà-Nội-2024-à1B2c3D4e5F6g7H8\n",  # some of these take more than one byte
        "TOKEN=a1B2c3D4e5F6g7H8i9J0\n",
    ],
)
@pytest.mark.parametrize("behind", ["", "=" * 60])
def test_a_file_in_base64_may_have_any_letters_and_more_behind_it_than_it_needs(text: str, behind: str) -> None:
    # Given a variable with a file that a guest wrote.
    value = _in_base64(text) + behind
    # When the engine looks for copies in a file of the user.
    copies = _in_config(_server(env={"CRM": value})).only_hidden()
    # Then the key is found by itself and in base64.
    key = text.partition("TOKEN=")[2].strip()
    assert copies.without(f"it is {key}.") == f"it is {hidden(key)}."
    assert copies.held(value.encode()) is True


def _php(key: str) -> str:
    """A login of Google as PHP writes it, in a line of a file with settings."""
    return f"PORT=1\nGOOGLE_LOGIN='{json.dumps(_account(key, 1)).replace('/', chr(92) + '/')}'\n"


def _in_longer_lines(key: str) -> str:
    """With 76 letters in each, as many a program writes base64."""
    first, *lines, last = key.splitlines()
    how = [line for line in lines if ":" in line]
    letters = "".join(line for line in lines if ":" not in line)
    return "\n".join([first, *how, *([""] if how else []), *map("".join, batched(letters, 76, strict=False)), last, ""])


def _javascript(key: str) -> str:
    return "const key =\n  " + " +\n  ".join(f'"{line}\\n"' for line in key.splitlines()) + ";\n"


_WITH_A_PRIVATE_KEY: dict[str, Callable[[str], str]] = {
    "as it is": str,
    "in longer lines": _in_longer_lines,
    "in one line": lambda key: key.replace("\n", "\\n"),
    "in JSON": lambda key: json.dumps({"key": key}),
    "in JSON in JSON": lambda key: json.dumps({"config": json.dumps({"key": key})}),
    "PHP": _php,
    "PHP in base64": lambda key: _in_base64(_php(key)),
    "YAML": lambda key: yaml.safe_dump({"signing": {"key": key}}),
    "YAML in quotes": lambda key: yaml.safe_dump({"signing": {"key": key}}, default_style='"'),
    "YAML in base64": lambda key: _in_base64(yaml.safe_dump({"signing": {"key": key}}, default_style='"')),
    "with a certificate": lambda key: _lines(random.Random(1).randbytes(900), "CERTIFICATE") + key,
    "JavaScript": _javascript,
    "PHP in lines": lambda key: "$key = " + "\n  . ".join(f'"{line}\\n"' for line in key.splitlines()) + ";\n",
    "Python": lambda key: "KEY = (\n" + "\n".join(f"    '{line}\\n'" for line in key.splitlines()) + "\n)\n",
    "a list in JavaScript": lambda key: f"const key = {json.dumps(key.splitlines(), indent=2)}.join('\\n');\n",
    "a list in JSON": lambda key: json.dumps({"signing": {"key": key.splitlines()}}),
    "a list of lines of JavaScript": lambda key: json.dumps(
        {"signing-key": ["const key =", *(f'"{line}\\n" +' for line in key.splitlines())]}
    ),
    "JavaScript in JSON": lambda key: json.dumps({"run": _javascript(key)}),
    "JavaScript in JSON in a line": lambda key: f"PORT=1\nCRM='{json.dumps({'run': _javascript(key)})}'\n",
}


def _with_a_password(kind: str, number: int) -> str:
    """The file of a key with a password, with letters that are the same at each run."""
    letters = random.Random(number)
    if kind.startswith("rsa"):  # as OpenSSL wrote it: before the lines, two others say how to open it
        how = f"Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,{letters.randbytes(16).hex().upper()}\n\n"
        lines = encodebytes(letters.randbytes(1190)).decode()
        return f"-----BEGIN RSA PRIVATE KEY-----\n{how}{lines}-----END RSA PRIVATE KEY-----\n"

    def with_sizes(*parts: bytes) -> bytes:
        return b"".join(len(part).to_bytes(4) + part for part in parts)

    how = with_sizes(b"aes256-ctr", b"bcrypt", with_sizes(letters.randbytes(16)) + (24).to_bytes(4))
    public = with_sizes(with_sizes(b"ssh-ed25519", letters.randbytes(32)))
    lines = b"openssh-key-v1\0" + how + (1).to_bytes(4) + public + with_sizes(letters.randbytes(160))
    return _lines(lines, "OPENSSH PRIVATE KEY")


def _private_part(key: _PrivateKey) -> bytes:
    match key:
        case RSAPrivateKey():
            number = key.private_numbers().d
            return number.to_bytes((number.bit_length() + 7) // 8)
        case EllipticCurvePrivateKey():
            return key.private_numbers().private_value.to_bytes((key.curve.key_size + 7) // 8)
        case _:
            return key.private_bytes_raw()


def _from_lines(file: str) -> bytes:
    """The bytes of a key, without the two lines that say what is encrypted, and how."""
    return b64decode("".join(line for line in file.splitlines() if "-----" not in line and ":" not in line))


@pytest.mark.parametrize("kind", [*_MAKE_PRIVATE, "rsa with a password", "ed25519 with a password"])
@pytest.mark.parametrize("way", _WITH_A_PRIVATE_KEY)
def test_a_private_key_is_found_in_every_way_to_write_it(way: str, kind: str) -> None:
    # Given a server that gets a private key in one of these ways, and a user who has another one of the kind.
    keys = [_MAKE_PRIVATE[kind.partition(" ")[0]](number) for number in range(2)]
    ours, theirs = (
        _with_a_password(kind, number)
        if kind.endswith("password")
        else key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()).decode()
        if kind in {"rsa", "ecdsa384", "ecdsa521"}
        else key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
        for number, key in enumerate(keys)
    )
    copies = _in_config(_server(env={"CRM_SIGNING": _WITH_A_PRIVATE_KEY[way](ours)})).only_hidden()
    public = keys[0].public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
    assert copies.without(public) == public
    # When the engine looks for copies in the files of the user, each of which has a key in all of these ways.
    for write in _WITH_A_PRIVATE_KEY.values():
        clean = [copies.without(write(key)) for key in (ours, theirs)]
        # Then the other one stays, with all that stands around it.
        assert clean[1] == write(theirs)
        assert clean[0] != write(ours)
        assert copies.held(clean[0].encode()) is False
    # And nothing is left of what only the first one has.
    before, behind = (_from_lines(text) for text in (ours, copies.without(ours)))
    secret = before[-64:] if kind.endswith("password") else _private_part(keys[0])
    assert (secret in before, secret in behind, len(behind)) == (True, False, len(before))


def test_a_word_that_says_what_the_next_one_is_for_is_no_secret() -> None:
    # Given a file with headers, of which one has such a word before its password.
    config = _server(env={"CRM": f"PORT=1\nAuthorization: Token {SHORT}\nX-Auth-Token: {SHORT}3\n"})
    # When the engine looks for the secrets in it.
    found = _in_config(config)
    # Then the words that say so are none.
    assert [*found] == [SHORT, f"{SHORT}3"]


def _nested() -> str:
    """Files in base64 in each other, in each of which the next one stands three times."""
    value = "TOKEN=a1B2c3D4e5F6g7H8\nNAME=northwind-2024\n"
    while len(value) < 24_000:
        packed = _in_base64(value)
        value = f"token={packed}\nBasic {packed}\npassword: '{packed}'\n"
    return _in_base64(value)


def _packed_again(value: str) -> str:
    while len(value) < 90_000:
        value = _in_base64(f"token={value}")
    return value


_HOLDING_UP: dict[str, Callable[[], str]] = {
    "files in each other": _nested,
    "files in each other, one in each": lambda: _packed_again("TOKEN=a1B2c3D4e5F6g7H8\n"),
    "names without a value": lambda: "password=" * 14_000,
    "a value without an end": lambda: "password='" * 12_000,
    "an address without an end": lambda: "a" * 128_000,
    "addresses": lambda: "a://" * 32_000,
    "lines of keys": lambda: "-----BEGIN PRIVATE KEY-----\n" * 4_500,
    "a key without an end": lambda: "-----BEGIN PRIVATE KEY-----" + "\\n" * 60_000,
    "names of keys": lambda: "-----BEGIN " * 11_000 + "A" * 5_000,
    "lines of PuTTY": lambda: "Public-Lines: 1\n" * 8_000,
    "backslashes": lambda: "password" + "\\" * 120_000,
    "blanks": lambda: "password" + " " * 120_000,
    "commas": lambda: "password=" + ",a" * 60_000,
    "words": lambda: "a1B2c3D4e5F6g7H8 " * 7_500,
    "values with one long name": lambda: json.dumps({"auth" * 15_000: ["a1b2"] * 3_000}),
    "tags": lambda: "<password>" * 12_000,
    "logins for PostgreSQL": lambda: "a:5432:" * 17_000,
    "keys with a value": lambda: 'key="a" value=' * 9_000,
    "a key without an end of its value": lambda: "key=" + "a" * 120_000,
    "keys in a row before a value": lambda: "key=" * 32_000 + "a value=",
    "a path": lambda: "password=" + "/a." * 40_000 + "!",
}


def _found_in(value: str) -> int:
    names = ("NOTE_1", "NOTE_2", "NOTE_3", "NOTE_TOKEN", "NOTE_PASSWORD")
    config = _server(
        env={**dict.fromkeys(names, value), "DB_PASSWORD": SHORT},
        args=["--note", value, "--key", value],
        headers={"X-Id" * 1_000_000: value},  # a name can be as long as the file
    )
    return len(_in_config(config))


@pytest.mark.parametrize("text", _HOLDING_UP)
def test_a_value_that_a_guest_made_up_holds_nobody_up(another_process: IsolatedCalls, text: str) -> None:
    # Given variables with a text on which a careless search takes time without an end.
    value = _HOLDING_UP[text]()
    assert 50_000 < len(value) < 130_000
    # When the engine looks for the secrets in them, in another process.
    found = another_process.call(10, _found_in, value)
    # Then that ends, and the password beside them is found.
    assert found >= 1


def test_an_old_config_can_be_nested_as_deep_as_it_likes() -> None:
    # Given a config with lists in each other, and with a password.
    text = f'{{"env": {{"A": {"[" * 900}{"]" * 900}, "DB_PASSWORD": "{SHORT}"}}}}'
    # When the engine looks for the secrets in it.
    found = file_secrets("openclaw.json.bak", text.encode(), free=False, source_tool_names=())
    # Then it finds the password.
    assert [*found] == [SHORT]
