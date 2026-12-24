#!/usr/bin/env python3
"""Privacy Automated Preflight: the GitHub Action's one file.

Runs inside the customer's own GitHub on a proposed change (pull request). It reads only the lines the change adds,
picks out NAMES, and sends only those names to Privacy Automated:

    keys        names of keys and settings (OPENAI_API_KEY), never their values: read from the environment, or written in
                a configuration file, and since 0.7.0 in a Python settings file
    hosts       web addresses, the host only (api.openai.com), never the path or query
    packages    software packages the change adds (npm `openai`, PyPI `anthropic`)
    fields      names of new database fields (diagnosis, date_of_birth), and since 0.6.0 of fields declared in
                application code, only where the name points to personal data
    regions     cloud regions a database or file store is set up in (ap-south-1), with the kind of store

With them it sends the repository's name, the change's number, its commit id, and the owners its owners file
(CODEOWNERS) names for the files where each name was found. It never sends a value, a secret, a file, a file name or
a line of code. Every request it makes is printed to the job log (``--show``) so a reviewer can see what left.

Privacy Automated answers with the note. File names never leave GitHub: the note marks where a name was found with
``{{where:<kind>:<name>}}`` and this script fills in the file links itself.

How it reads (0.2.0, founder PF-3 Q7): it asks the code host's own interface for the change, so no history is
downloaded. Each host supplies its own reader (``ChangeSource``). Where a host's interface cannot give the whole change (GitHub stops at 3,000 files and
leaves out a very large file's lines), every host falls back to fetching just the two commits it needs.

The first look (founder, PF-3 Q8): it reads the names in the whole repository as it stands, from one fetched commit,
skipping lock files and copied-in code, and sends them in pieces. Run by hand (``workflow_dispatch``), or since 0.5.0
on its own on the day it is installed (robot upgrade 5, founder 15 Dec 2026): when the workflow file lands on the
default branch, it asks Privacy Automated whether this repository has had a first look, and takes one if not.

On GitLab, Bitbucket and Azure DevOps (0.3.0, seventh build) it runs as a step of the pipeline, reads the change
from the pipeline's own checkout, and writes its note on the merge or pull request with a token the customer gives it
(or, without one, in the job log only). The repository's name is sent with its host.

Since 0.3.0 it also reads a change's infrastructure files (Terraform, CloudFormation/SAM) for new ways out for an AI
agent: the kind of path, and the names of the actions, roles or keys that open it.

Standard library only, Python 3.9 or later, and the ``git`` command every runner already has.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

VERSION = "0.7.0"
MARK = "<!-- privacy-automated-preflight -->"
HELD = "This change is held until your privacy lead presses Looked in Privacy Automated. Then run this check again."
DEFAULT_URL = "https://app.privacyautomated.ai/api/preflight/v1/changes"
WAIT_AT_MOST = 120  # seconds in all spent waiting when Privacy Automated says "slow down" (a note within 2 minutes)
LIMIT = 2000  # names of each kind sent at most; past it the request says how many were left out


# --- Reading the change -------------------------------------------------------------------------------------------


@dataclass
class Found:
    """The names found, each with the files it was found in (kept here, never sent)."""

    keys: dict[str, set[str]] = field(default_factory=dict)
    hosts: dict[str, set[str]] = field(default_factory=dict)
    packages: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    fields: dict[str, set[str]] = field(default_factory=dict)
    regions: dict[tuple[str, str, str], set[str]] = field(default_factory=dict)
    # what the change adds to each piece of compute (Plan: Seventh build): names only, with the file kept here
    reach: list[dict] = field(default_factory=list)
    reach_unread: int = 0      # parts of the change's infrastructure files that could not be read
    # managed policies the change writes (Eighth build): by NAME, with their text where it could be read. The name
    # alone is sent; the text stays here, for the fresh drill the workflow may run in the customer's test account
    stops: dict[str, dict] = field(default_factory=dict)

    def add(self, kind: str, name, path: str) -> None:
        getattr(self, kind).setdefault(name, set()).add(path)

    def empty(self) -> bool:
        return not (self.keys or self.hosts or self.packages or self.fields or self.regions or self.reach
                    or self.reach_unread)


def changed_files(diff: str) -> list[str]:
    """Every file the change touches, from ``git diff``: those it adds to, takes lines from, or deletes."""
    out: list[str] = []
    for line in diff.splitlines():
        if line.startswith(("--- a/", "+++ b/")) and line[6:] not in out:
            out.append(line[6:])
    return out


def added_lines(diff: str) -> dict[str, list[str]]:
    """file path -> the lines the change adds to it, from ``git diff --unified=0``."""
    out: dict[str, list[str]] = {}
    path = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            p = line[4:]
            path = None if p == "/dev/null" else p[2:] if p.startswith("b/") else p
            if path is not None:
                out.setdefault(path, [])
        elif line.startswith("+") and not line.startswith("+++") and path is not None:
            out[path].append(line[1:])
    return out


# Keys and settings: in configuration files every key on an added line; in code only names read from the
# environment, so a constant named MAX_RETRIES in code is never sent.
ENV_FILE = re.compile(r"(^|/)\.env(\.[\w.-]+)?$|\.env\.(example|sample|template)$", re.I)
CONFIG_FILE = re.compile(r"\.(ya?ml|toml|ini|cfg|conf|properties|tfvars)$|(^|/)(app|values|config|settings)[\w.-]*\.json$",
                         re.I)
ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=")
CONFIG_KEY = re.compile(r"^\s*-?\s*[\"']?([A-Za-z_][A-Za-z0-9_.-]*)[\"']?\s*[:=]")
# A key written straight into a Python settings file (0.7.0), such as MIXPANEL_TOKEN = "...": read as the same line in a
# .env file is, so its name is sent and never what it is set to. In other Python files a constant is only a constant.
PY_SETTINGS = re.compile(r"(^|/)(settings|config|configs|conf|secrets|credentials)/[^/]+\.py$|"
                         r"(^|/)([\w-]*_)?(settings|config|conf|secrets|credentials)(_[\w-]*)?\.py$", re.I)
PY_SETTING = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*(?::[^=]+)?=(?!=)")
CODE_ENV = [
    re.compile(r"os\.environ(?:\.get)?\s*[\[(]\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']"),
    re.compile(r"os\.getenv\(\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']"),
    re.compile(r"process\.env\.([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"process\.env\[\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']"),
    re.compile(r"import\.meta\.env\.([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"\bENV\[\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']"),
    re.compile(r"\bENV\.fetch\(\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']"),
    re.compile(r"os\.Getenv\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\""),
    re.compile(r"System\.getenv\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\""),
    re.compile(r"Environment\.GetEnvironmentVariable\(\s*\"([A-Za-z_][A-Za-z0-9_]*)\""),
    re.compile(r"\$\{\{\s*secrets\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}"),
]
# A config key is sent only when it looks like a setting for something outside: upper case with a separator, or a
# name holding a key word. Ordinary YAML keys (name, image, steps) are not sent.
KEYISH = re.compile(r"(key|token|secret|password|dsn|url|endpoint|host|api)", re.I)

HOST = re.compile(r"\b(?:https?|wss?)://([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+)")
NOT_A_HOST = re.compile(r"(^|\.)(localhost|example\.(com|org|net)|test|invalid|local|internal)$|^\d+\.\d+\.\d+\.\d+$")

# Fields: new columns in migrations and models.
FIELD_PATTERNS = [
    re.compile(r"\bADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)[\"`\]]?\s+[A-Za-z]", re.I),
    re.compile(r"\badd_column\s*\(?\s*:\w+\s*,\s*:([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"\bt\.(?:string|text|integer|bigint|float|decimal|boolean|date|datetime|timestamp|json|jsonb|uuid|binary|references)\s+:([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*models\.\w+Field\("),
    re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?::\s*Mapped\[[^\]]*\]\s*)?=\s*(?:sa\.|db\.)?(?:Column|mapped_column)\("),
    re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*Mapped\["),
    re.compile(r"migrations\.AddField\([^)]*name\s*=\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']"),
]
SQL_FILE = re.compile(r"\.sql$", re.I)
SQL_COLUMN = re.compile(r"^\s*[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)[\"`\]]?\s+(?:varchar|character|char|text|int|integer|bigint|smallint|serial|bigserial|numeric|decimal|real|double|float|bool|boolean|date|time|timestamp|timestamptz|json|jsonb|uuid|bytea|blob|enum|inet)\b", re.I)
SQL_NOT_A_COLUMN = {"primary", "constraint", "unique", "foreign", "check", "key", "index", "create", "alter", "table"}
PRISMA_FILE = re.compile(r"\.prisma$")
PRISMA_FIELD = re.compile(r"^\s+([A-Za-z_][A-Za-z0-9_]*)\s+[A-Z][A-Za-z0-9]*(\[\])?\??(\s|$)")
TYPEORM_COLUMN = re.compile(r"@(?:Column|PrimaryColumn)\b")
TS_PROPERTY = re.compile(r"^\s*(?:public\s+|private\s+|readonly\s+)*([A-Za-z_][A-Za-z0-9_]*)[!?]?\s*:")
SCHEMA_FILE = re.compile(r"(schema[\w.-]*\.json|openapi[\w.-]*\.(ya?ml|json)|swagger[\w.-]*\.(ya?ml|json))$", re.I)
SCHEMA_PROPERTY = re.compile(r"^\s*[\"']?([A-Za-z_][A-Za-z0-9_]*)[\"']?\s*:\s*(\{|$)")
SCHEMA_WORDS = {"properties", "type", "items", "required", "components", "schemas", "paths", "definitions",
                "allOf", "anyOf", "oneOf", "responses", "content", "parameters", "requestBody", "example", "examples"}

# Fields declared in application code (0.6.0): a dataclass, a type, a struct, a form. Code declares far more names than a
# database does, so only those whose name points to personal data are kept: the words below are the ones Privacy
# Automated matches a field on (apps/api/src/preflight/hints.py and match.py; a test holds the two equal). Any other
# name in code stays where it is. One line at a time, as a change shows only the lines it adds.
PERSONAL_WORDS = frozenset({
    "diagnosis", "diagnoses", "icd10", "icd 10", "medication", "medications", "prescription", "prescriptions",
    "allergy", "allergies", "symptom", "symptoms", "medical history", "medical record", "medical condition",
    "health condition", "blood type", "disability", "disabilities", "pregnancy", "pregnant", "mental health",
    "lab result", "lab results", "health record", "health data", "genetic", "genotype", "genome", "dna",
    "biometric", "biometrics", "faceprint", "face embedding", "face template", "face vector", "voiceprint",
    "iris scan", "iris template", "retina scan", "palm print", "fingerprint template", "race", "ethnicity",
    "ethnic origin", "ethnic group", "political party", "political affiliation", "political view",
    "political views", "political opinion", "religion", "religious affiliation", "religious belief", "faith",
    "trade union", "union member", "union membership", "sexual orientation", "sex life", "sexuality",
    "criminal record", "criminal history", "conviction", "convictions", "offence", "offense", "arrest record",
    "citizenship", "immigration status", "visa status", "residency status", "latitude", "longitude", "geolocation",
    "gps", "geo point", "precise location", "card number", "credit card", "debit card", "cvv", "cvc", "iban",
    "bank account", "routing number", "sort code", "ssn", "social security number", "national id",
    "passport number", "passport no", "driver license", "drivers license", "driving licence", "tax id", "nino",
    "aadhaar", "is minor", "is child", "parental consent", "parent consent", "guardian consent", "guardian email",
    "coppa",
})
BIRTH_WORDS = frozenset({
    "birthdate", "birthday", "birthdt", "borndate", "bornon", "dateborn", "dateofbirth", "dob",
})
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_N = r"(?P<n>[A-Za-z_][A-Za-z0-9_]*)"
# a type as Python writes it, ended by what may follow it, so a sentence in a docstring is not one
_PY_TYPE = r"[\"']?[A-Za-z_][\w.]*(?:\[[^#]*\])?[\"']?(?:\s*\|\s*[\"']?[A-Za-z_][\w.]*(?:\[[^=#|]*\])?[\"']?)*"
_PYTHON = (
    re.compile(rf"(?:^|[(,])\s*{_N}\s*:\s*{_PY_TYPE}\s*(?==|,|\)|#|$)"),
    re.compile(rf"^\s*self\.{_N}\s*(?::[^=]+)?=(?!=)"),
    re.compile(rf"^\s*{_N}\s*=\s*(?:\w+\.)*(?:\w*Field|(?<=fields\.)\w+|(?<=forms\.)\w+)\("),
)
# TypeScript and JavaScript: a property whose value starts as a type or a schema does (string, Date, {, z.string()),
# so `latitude: 5` and `dob: user.dob` are not declarations
_SCRIPT = (
    re.compile(rf"(?:^|[{{;,(])\s*(?:(?:public|private|protected|readonly|static|declare|override)\s+)*[\"']?{_N}[\"']?"
               r"\s*[?!]?\s*:\s*(?:string|number|boolean|bigint|any|unknown|null|undefined|object|[A-Z]\w*|\{|\[|"
               r"(?:z|yup|joi|t|v|s|types|schema)\.\w+)"),
    re.compile(rf"^\s*(?:(?:public|private|protected|readonly|static)\s+)+#?{_N}\s*[;=]"),
)
_TYPE = r"[A-Za-z_][\w.]*(?:<[^;=()]*>)?(?:\[\])?\??"
_NOT_A_TYPE = r"(?!(?:return|throw|new|package|import|using|else|await|yield|goto|case|delete|in|is|as|typeof)\b)"
_TYPED = (   # Java, C# and Dart: the type before the name, alone on a line or in a record's or a constructor's list
    re.compile(rf"^\s*(?:@\w+(?:\([^)]*\))?\s*)*(?:(?:public|private|protected|internal|static|final|readonly|required|"
               rf"virtual|override|volatile|transient|const|late|init|sealed)\s+)*{_NOT_A_TYPE}{_TYPE}\s+{_N}\s*"
               r"(?:;|=(?!=)|\{\s*(?:get|$)|$)"),
    re.compile(rf"[(,]\s*(?:@\w+(?:\([^)]*\))?\s*)*(?:final\s+|required\s+)*{_NOT_A_TYPE}{_TYPE}\s+{_N}\s*(?=[,)])"),
    re.compile(rf"^\s*(?:final\s+)?{_NOT_A_TYPE}{_TYPE}\s+{_N},\s*$"),
)
_BOUND = (re.compile(rf"\b(?:val|var|let)\s+{_N}\s*(?::|=)"),
          re.compile(rf"(?:^|[(,])\s*{_N}\s*:\s*[A-Z\[]"))       # Kotlin, Swift, Scala
_GO = (re.compile(rf"^\s+{_NOT_A_TYPE}{_N}\s+(?:\*|\[\])*[A-Za-z_][\w.]*(?:\[[\w.]+\][\w.*]+)?\s*(?:`[^`]*`)?\s*(?://.*)?$"),)
_RUST = (re.compile(rf"(?:^|[{{(,])\s*(?:pub(?:\([^)]*\))?\s+)?{_N}\s*:\s*&?(?:'\w+\s+)?[A-Za-z][\w:]*(?:<.*>)?\s*(?=,|\}}|\)|$)"),)
_PHP = (re.compile(rf"\b(?:public|private|protected|var|readonly)\s+(?:(?:static|readonly)\s+)*(?:\??[\w\\|]+\s+)?\${_N}"),)
_RUBY = (re.compile(rf"^\s*(?:attribute|field|property)\s*\(?\s*:{_N}"),)
_RUBY_ATTRS = re.compile(r"^\s*attr_(?:accessor|reader|writer)\s+(.*)")
_GRAPHQL = (re.compile(rf"^\s*{_N}\s*(?:\([^)]*\))?\s*:\s*\[?[A-Z]\w*"),)
_PROTO = (re.compile(rf"^\s*(?:repeated\s+|optional\s+|required\s+)?[A-Za-z_][\w.]*\s+{_N}\s*=\s*\d+"),)
CODE_FIELDS = {
    **dict.fromkeys(("py", "pyi"), _PYTHON),
    **dict.fromkeys(("ts", "tsx", "mts", "cts", "js", "jsx", "mjs", "cjs", "vue", "svelte"), _SCRIPT),
    **dict.fromkeys(("java", "cs", "dart"), _TYPED), **dict.fromkeys(("kt", "kts", "swift", "scala"), _BOUND),
    "go": _GO, "rs": _RUST, "php": _PHP, "rb": _RUBY, **dict.fromkeys(("graphql", "gql"), _GRAPHQL), "proto": _PROTO}
# a test's made-up person is not a field the product holds
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|spec|specs|fixtures|testdata|__mocks__)/|(^|/)(test_[^/]*|conftest)\.py$|"
                       r"[._-](test|tests|spec)\.\w+$|(Test|Tests|Spec)\.(java|kt|cs|scala|swift|php)$")
COMMENT = re.compile(r"^\s*(#(?!\[)|//|/\*|\*|--|<!--)")
TOO_LONG = 1000   # characters: a longer line is generated, not declared by hand


def points_to_personal_data(name: str) -> bool:
    """Whether a field's name holds one of the words Privacy Automated matches a field on. Read as Privacy Automated
    reads it: ``diagnosisCode``, ``diagnosis_code`` and ``DiagnosisCode`` are the same words."""
    words = [w.lower() for w in re.split(r"[^A-Za-z0-9]+", _CAMEL.sub(" ", name)) if w]
    phrases = {" ".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, min(i + 4, len(words)) + 1)}
    if phrases & PERSONAL_WORDS:
        return True
    parts = [w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", name)]
    return any("".join(parts[i:j]) in BIRTH_WORDS for i in range(len(parts)) for j in range(i + 1, len(parts) + 1))


def read_code_fields(path: str, lines: list[str], found: Found) -> None:
    """The fields application code declares, kept only where the name points to personal data."""
    patterns = CODE_FIELDS.get(path.rsplit(".", 1)[-1].lower() if "." in path else "")
    if not patterns or TEST_FILE.search(path):
        return
    for line in lines:
        if len(line) > TOO_LONG or COMMENT.match(line):
            continue
        names = [m.group("n") for pat in patterns for m in pat.finditer(line)]
        if patterns is _RUBY and (m := _RUBY_ATTRS.match(line)):
            names += re.findall(r":([A-Za-z_][A-Za-z0-9_]*)", m.group(1))
        for name in names:
            if len(name) <= 200 and points_to_personal_data(name):
                found.add("fields", name, path)


# Regions. AWS is read with the kind of store set up near it; Google Cloud is sent as seen.
AWS_REGION = re.compile(r"\b((?:us|eu|ap|ca|sa|me|af|il|mx)-(?:north|south|east|west|central|northeast|southeast|northwest|southwest)-\d)\b")
GCP_REGION = re.compile(r"\b((?:asia|europe|us|northamerica|southamerica|australia|me|africa)-(?:north|south|east|west|central|northeast|southeast|northwest|southwest)\d{1,2})\b")
AZURE_LOCATION = re.compile(r"""\blocation\s*[=:]\s*["']([A-Za-z][A-Za-z0-9 ]{2,30})["']""")
INFRA_FILE = re.compile(r"\.(tf|tfvars|hcl|ya?ml|json|ts|py|go)$", re.I)
DATABASE_WORDS = re.compile(r"aws_db_instance|aws_rds_cluster|aws_dynamodb_table|aws_docdb|aws_redshift|aws_neptune|"
                            r"aws_elasticache|AWS::RDS::|AWS::DynamoDB::|AWS::DocDB::|AWS::Redshift::|DatabaseInstance|"
                            r"DatabaseCluster|dynamodb\.Table|rds\.|google_sql_database|google_spanner|google_bigquery_dataset|"
                            r"google_firestore", re.I)
STORE_WORDS = re.compile(r"aws_s3_bucket|AWS::S3::Bucket|s3\.Bucket|aws_efs_file_system|google_storage_bucket", re.I)

# Packages: manifest files, read whole at both ends of the change (here, on the runner) and compared.
NPM_SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
REQ_LINE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(?:[<>=!~;@ ]|$)")
PYPROJECT_DEP = re.compile(r"^\s*[\"']([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*[<>=!~;\"' ]")
POETRY_DEP = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*=\s*[\"{]")
GO_REQ = re.compile(r"^\s*(?:require\s+)?([a-z0-9.-]+\.[a-z]{2,}/[^\s]+)\s+v\d")
GEM = re.compile(r"^\s*gem\s+[\"']([A-Za-z0-9_.-]+)[\"']")
CARGO_DEP = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=\s*[\"{]")


def _pypi(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read_keys(path: str, lines: list[str], found: Found) -> None:
    is_env = bool(ENV_FILE.search(path))
    py = bool(PY_SETTINGS.search(path)) and not TEST_FILE.search(path)
    is_config = py or bool(CONFIG_FILE.search(path))
    for line in lines:
        if is_env:
            m = ENV_LINE.match(line)
            if m:
                found.add("keys", m.group(1), path)
            continue
        for pat in CODE_ENV:
            for m in pat.finditer(line):
                found.add("keys", m.group(1), path)
        if is_config:
            m = (PY_SETTING if py else CONFIG_KEY).match(line)
            if m:
                k = m.group(1)
                if (re.fullmatch(r"[A-Z][A-Z0-9]*([_.-][A-Z0-9]+)+", k) or KEYISH.search(k)) and len(k) > 2:
                    found.add("keys", k, path)


def read_hosts(path: str, lines: list[str], found: Found) -> None:
    for line in lines:
        for m in HOST.finditer(line):
            h = m.group(1).lower().rstrip(".")
            if not NOT_A_HOST.search(h):
                found.add("hosts", h, path)


def read_fields(path: str, lines: list[str], found: Found) -> None:
    sql = bool(SQL_FILE.search(path))
    prisma = bool(PRISMA_FILE.search(path))
    schema = bool(SCHEMA_FILE.search(path))
    column_next = False
    for line in lines:
        for pat in FIELD_PATTERNS:
            m = pat.search(line)
            if m:
                found.add("fields", m.group(1), path)
        if sql:
            m = SQL_COLUMN.match(line)
            if m and m.group(1).lower() not in SQL_NOT_A_COLUMN:
                found.add("fields", m.group(1), path)
        if prisma:
            m = PRISMA_FIELD.match(line)
            if m and m.group(1) not in ("model", "enum", "datasource", "generator"):
                found.add("fields", m.group(1), path)
        if path.endswith((".ts", ".tsx")):
            if TYPEORM_COLUMN.search(line):
                column_next = True
                m = TS_PROPERTY.match(line.split(")", 1)[-1])
                if m and "@" not in m.group(0):
                    found.add("fields", m.group(1), path)
                    column_next = False
                continue
            if column_next:
                m = TS_PROPERTY.match(line)
                if m:
                    found.add("fields", m.group(1), path)
                column_next = False
        if schema:
            m = SCHEMA_PROPERTY.match(line)
            if m and m.group(1) not in SCHEMA_WORDS and not m.group(1).startswith("x-"):
                found.add("fields", m.group(1), path)


def read_regions(path: str, lines: list[str], found: Found) -> None:
    if not INFRA_FILE.search(path):
        return
    text = "\n".join(lines)
    kind = "database" if DATABASE_WORDS.search(text) else "file store" if STORE_WORDS.search(text) else "other"
    for m in AWS_REGION.finditer(text):
        found.add("regions", ("aws", m.group(1), kind), path)
    for m in GCP_REGION.finditer(text):
        found.add("regions", ("gcp", m.group(1), kind), path)
    if "azurerm_" in text or "Microsoft." in text:   # an Azure location, in the form Azure names it (westeurope)
        for m in AZURE_LOCATION.finditer(text):
            found.add("regions", ("azure", "".join(m.group(1).split()).lower(), kind), path)


def npm_deps(text: str | None) -> set[str]:
    try:
        doc = json.loads(text or "{}")
    except ValueError:
        return set()
    return {n for s in NPM_SECTIONS for n in (doc.get(s) or {}) if isinstance(doc.get(s), dict)}


def line_deps(text: str | None, kind: str) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    section = ""
    for line in (text or "").splitlines():
        s = line.split("#", 1)[0] if kind != "go" else line.split("//", 1)[0]
        if kind in ("pyproject", "cargo") and re.match(r"^\s*\[", s):
            section = s.strip()
            continue
        if kind == "requirements":
            if s.strip().startswith(("-", "git+", "http")):
                continue
            m = REQ_LINE.match(s)
            if m:
                out.add(("pypi", _pypi(m.group(1))))
        elif kind == "pyproject":
            m = PYPROJECT_DEP.match(s)
            if m and ("dependencies" in section or section in ("[project]", "") or "optional-dependencies" in section
                      or "dependency-groups" in section):
                out.add(("pypi", _pypi(m.group(1))))
            m = POETRY_DEP.match(s)
            if m and "poetry" in section and "dependencies" in section and m.group(1).lower() != "python":
                out.add(("pypi", _pypi(m.group(1))))
        elif kind == "pipfile":
            m = POETRY_DEP.match(s)
            if m and m.group(1).lower() != "python":
                out.add(("pypi", _pypi(m.group(1))))
        elif kind == "go":
            m = GO_REQ.match(s)
            if m:
                out.add(("go", m.group(1)))
        elif kind == "gem":
            m = GEM.match(s)
            if m:
                out.add(("rubygems", m.group(1)))
        elif kind == "cargo":
            m = CARGO_DEP.match(s)
            if m and "dependencies" in section:
                out.add(("crates", m.group(1)))
    return out


def manifest_kind(path: str) -> str | None:
    base = path.rsplit("/", 1)[-1]
    if base == "package.json":
        return "npm"
    if re.fullmatch(r"requirements[\w.-]*\.(txt|in)", base):
        return "requirements"
    return {"pyproject.toml": "pyproject", "Pipfile": "pipfile", "go.mod": "go", "Gemfile": "gem",
            "Cargo.toml": "cargo"}.get(base)


def read_packages(path: str, before: str | None, after: str | None, found: Found) -> None:
    kind = manifest_kind(path)
    if kind is None:
        return
    if kind == "npm":
        for n in sorted(npm_deps(after) - npm_deps(before)):
            found.add("packages", ("npm", n), path)
        return
    for p in sorted(line_deps(after, kind) - line_deps(before, kind)):
        found.add("packages", p, path)


# --- New ways out for an AI agent (Plan: Seventh build) ---------------------------------------------------------------
#
# Infrastructure files (Terraform on AWS, Google Cloud and Azure; AWS's own CloudFormation and SAM) are read whole, as
# they stand at both ends of the change, here on the runner. For each piece of compute it finds the identity it runs
# as, what that identity is let do, the settings it holds and whether it sits in a private network; what the head has
# and the base had not is what the change adds. Only NAMES leave: the agent's name as written in the code, the kind of
# path, and the names that make it (an action like s3:GetObject, a role like roles/aiplatform.user, a setting's name).
# Never a value, a bucket's or table's name, a policy's text or a file name.

PATH_KINDS = ("own_calls", "another_identity", "outside_key", "open_internet", "model")

# AWS actions, by the kind of path they open
AWS_DATA = re.compile(r"^(s3|dynamodb|rds|rds-data|rds-db|redshift-data|es|aoss):", re.I)
AWS_SECRET = re.compile(r"^(secretsmanager:GetSecretValue|ssm:GetParameters?|secretsmanager:\*|ssm:\*)$", re.I)
AWS_IDENTITY = re.compile(r"^(sts:AssumeRole\w*|sts:\*|iam:PassRole|iam:\*)$", re.I)
AWS_MODEL = re.compile(r"^(bedrock:(InvokeModel\w*|Converse\w*|InvokeAgent|InvokeFlow|\*)|bedrock-agentcore:Invoke\w*)$",
                       re.I)
# A grant of everything counts as every kind of path a grant can open (founder, 14 Dec 2026, change 2)
EVERY_PATH = ("own_calls", "another_identity", "outside_key", "model")
AWS_ADMIN = {"*", "AdministratorAccess", "PowerUserAccess"}
AWS_MANAGED = {"AdministratorAccess": ["AdministratorAccess"], "PowerUserAccess": ["PowerUserAccess"], "AmazonS3FullAccess": ["s3:*"],
               "AmazonS3ReadOnlyAccess": ["s3:GetObject"], "AmazonDynamoDBFullAccess": ["dynamodb:*"],
               "AmazonDynamoDBReadOnlyAccess": ["dynamodb:GetItem"], "AmazonRDSDataFullAccess": ["rds-data:*"],
               "AmazonBedrockFullAccess": ["bedrock:*"], "AmazonBedrockLimitedAccess": ["bedrock:InvokeModel"],
               "SecretsManagerReadWrite": ["secretsmanager:*"]}
# Google Cloud roles
GCP_DATA = re.compile(r"^roles/(storage|bigquery|datastore|firestore|cloudsql|spanner|bigtable|alloydb)\.", re.I)
GCP_SECRET = re.compile(r"^roles/secretmanager\.(secretAccessor|admin)$", re.I)
GCP_IDENTITY = re.compile(r"^roles/iam\.(serviceAccountUser|serviceAccountTokenCreator|workloadIdentityUser)$", re.I)
GCP_MODEL = re.compile(r"^roles/(aiplatform\.(user|admin|endpointUser|expressUser)|ml\.developer)$", re.I)
GCP_ALL = re.compile(r"^roles/(owner|editor)$", re.I)
# Azure built-in roles
AZ_DATA = re.compile(r"^(Storage (Blob|Table|Queue|File) Data .*|Cosmos DB .*|DocumentDB Account Contributor|"
                     r"SQL DB Contributor|Azure Service Bus Data .*|Search Index Data .*)$", re.I)
AZ_SECRET = re.compile(r"^Key Vault (Secrets (User|Officer)|Administrator)$", re.I)
AZ_IDENTITY = re.compile(r"^Managed Identity Operator$", re.I)
AZ_MODEL = re.compile(r"^(Cognitive Services (OpenAI )?(User|Contributor)|Azure AI (User|Developer)|"
                      r"Azure AI Inference Deployment Operator)$", re.I)
AZ_ALL = re.compile(r"^(Owner|Contributor)$", re.I)

# Compute that may be an agent, and kinds that are always one
TF_COMPUTE = {
    "aws_lambda_function": ("aws", "function"), "aws_bedrockagent_agent": ("aws", "bedrock agent"),
    "aws_bedrockagentcore_agent_runtime": ("aws", "agentcore runtime"),
    "google_cloudfunctions2_function": ("gcp", "function"), "google_cloudfunctions_function": ("gcp", "function"),
    "google_cloud_run_v2_service": ("gcp", "cloud run service"), "google_cloud_run_service": ("gcp", "cloud run service"),
    "google_vertex_ai_reasoning_engine": ("gcp", "reasoning engine"),
    "azurerm_linux_function_app": ("azure", "function app"), "azurerm_windows_function_app": ("azure", "function app"),
    "azurerm_function_app_flex_consumption": ("azure", "function app"), "azurerm_container_app": ("azure", "container app"),
    "azurerm_linux_web_app": ("azure", "web app"), "azurerm_windows_web_app": ("azure", "web app"),
}
ALWAYS_AGENT = {"bedrock agent", "agentcore runtime", "reasoning engine"}
NAME_ATTR = {"aws_lambda_function": "function_name", "aws_bedrockagent_agent": "agent_name",
             "aws_bedrockagentcore_agent_runtime": "agent_runtime_name"}
INTERNET_TF = {"aws_nat_gateway", "aws_internet_gateway", "aws_egress_only_internet_gateway", "google_compute_router_nat",
               "azurerm_nat_gateway"}
CFN_COMPUTE = {"AWS::Lambda::Function": "function", "AWS::Serverless::Function": "function",
               "AWS::Bedrock::Agent": "bedrock agent", "AWS::BedrockAgentCore::Runtime": "agentcore runtime"}
CFN_INTERNET = {"AWS::EC2::NatGateway", "AWS::EC2::InternetGateway", "AWS::EC2::EgressOnlyInternetGateway"}
SETTING_KEY = re.compile(r"(key|token|secret|password|dsn|api|credential)", re.I)


def _blocks(text: str, start: re.Pattern) -> list[tuple[re.Match, str]]:
    """Each match of ``start`` (ending at an opening brace) with the body up to its matching closing brace. Strings
    and comments are stepped over, so a brace inside them does not count."""
    out = []
    for m in start.finditer(text):
        i, depth, n = m.end(), 1, len(text)
        while i < n and depth:
            c = text[i]
            if c == '"':
                i += 1
                while i < n and text[i] != '"':
                    i += 2 if text[i] == "\\" else 1
            elif c == "#" or (c == "/" and text[i:i + 2] == "//"):
                while i < n and text[i] != "\n":
                    i += 1
            elif c == "<" and text[i:i + 2] == "<<":       # a heredoc: skip to its closing word
                hm = re.match(r"<<-?\s*([A-Z_]+)\n", text[i:])
                if hm:
                    end = re.search(rf"^\s*{hm.group(1)}\s*$", text[i + hm.end():], re.M)
                    i += hm.end() + (end.end() if end else 0)
                    continue
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            i += 1
        out.append((m, text[m.end():i - 1]))
    return out


TF_RESOURCE = re.compile(r'^\s*(resource|data)\s+"([A-Za-z0-9_]+)"\s+"([A-Za-z0-9_-]+)"\s*\{', re.M)


def _tf_string(body: str, attr: str) -> str | None:
    m = re.search(rf'^\s*{attr}\s*=\s*"([^"$]*)"\s*$', body, re.M)
    return m.group(1) if m else None


def _ref(body: str, attr: str) -> list[tuple[str, str]]:
    """The resources an attribute refers to: [(type, label)]."""
    m = re.search(rf"^\s*{attr}\s*=\s*(.+)$", body, re.M)
    if not m:
        return []
    return re.findall(r"\b((?:aws|google|azurerm)_[a-z0-9_]+)\.([A-Za-z0-9_-]+)", m.group(1))


def _statement_actions(text: str) -> list[str]:
    """The action names an IAM policy text allows (jsonencode, a policy document data source, or JSON), leaving out
    a statement whose effect is Deny."""
    out: list[str] = []
    for m in re.finditer(r'["\']?(Action|actions|NotAction|not_actions)["\']?\s*[=:]\s*(\[[^\]]*\]|"[^"]*")', text):
        # the enclosing object: back to its unmatched opening brace
        depth, i = 0, m.start()
        while i > 0:
            i -= 1
            if text[i] == "}":
                depth += 1
            elif text[i] == "{":
                if depth == 0:
                    break
                depth -= 1
        j, depth = m.end(), 0
        while j < len(text):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                if depth == 0:
                    break
                depth -= 1
            j += 1
        obj = text[i:j]
        if re.search(r'["\']?(Effect|effect)["\']?\s*[=:]\s*["\']Deny["\']', obj):
            continue
        if m.group(1) in ("NotAction", "not_actions"):
            out.append("*")                 # every action but some: counts as everything
            continue
        out += re.findall(r'"([A-Za-z0-9-]+:[A-Za-z0-9*]+|\*)"', m.group(2))
    return out


def _aws_paths(actions: list[str]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for a in actions:
        if a in AWS_ADMIN:
            for p in EVERY_PATH:
                out.setdefault(p, set()).add(a)
            continue
        if AWS_DATA.match(a):
            out.setdefault("own_calls", set()).add(a)
        if AWS_SECRET.match(a):
            out.setdefault("outside_key", set()).add(a)
        if AWS_IDENTITY.match(a):
            out.setdefault("another_identity", set()).add(a)
        if AWS_MODEL.match(a):
            out.setdefault("model", set()).add(a)
    return out


def _role_paths(cloud: str, role: str) -> dict[str, set[str]]:
    if cloud == "gcp":
        pats = (("own_calls", GCP_DATA), ("outside_key", GCP_SECRET), ("another_identity", GCP_IDENTITY),
                ("model", GCP_MODEL))
        every = GCP_ALL
    else:
        pats = (("own_calls", AZ_DATA), ("outside_key", AZ_SECRET), ("another_identity", AZ_IDENTITY),
                ("model", AZ_MODEL))
        every = AZ_ALL
    out: dict[str, set[str]] = {}
    if every.match(role):
        for p in EVERY_PATH:
            out.setdefault(p, set()).add(role)
    for p, pat in pats:
        if pat.match(role):
            out.setdefault(p, set()).add(role)
    return out


def _merge(a: dict[str, set[str]], b: dict[str, set[str]]) -> None:
    for k, v in b.items():
        a.setdefault(k, set()).update(v)


def _settings(body: str) -> set[str]:
    """Names of the settings a piece of compute holds (environment variables, app settings), that look like a key."""
    names: set[str] = set()
    for _m, inner in _blocks(body, re.compile(r"\b(variables|environment_variables|app_settings)\s*=\s*\{")):
        names.update(re.findall(r'^\s*"?([A-Za-z_][A-Za-z0-9_.-]*)"?\s*=', inner, re.M))
    for _m, inner in _blocks(body, re.compile(r"\benv\s*\{")):
        n = re.search(r'^\s*name\s*=\s*"([A-Za-z_][A-Za-z0-9_.-]*)"', inner, re.M)
        if n:
            names.add(n.group(1))
    return {n for n in names if SETTING_KEY.search(n)}


@dataclass
class Compute:
    cloud: str
    kind: str
    name: str
    holders: set[tuple[str, str]] = field(default_factory=set)
    paths: dict[str, set[str]] = field(default_factory=dict)
    private_network: bool = False
    extra_identity: bool = False


UNREADABLE_POLICY = re.compile(r"^\s*(file|templatefile)\(|^\s*(var|local|module)\.|^\s*data\.(?!aws_iam_policy_document)")


def read_terraform(text: str) -> tuple[dict[tuple[str, str], Compute], bool]:
    """Every piece of compute in a set of Terraform files, keyed by (type, label), with what its identity is let do;
    and whether the files set up a route out to the internet."""
    out, internet, _unread = read_terraform_parts(text)
    return out, internet


def read_terraform_parts(text: str) -> tuple[dict[tuple[str, str], Compute], bool, set[tuple[str, ...]]]:
    """As read_terraform, and the parts it could not read: a policy whose text is not in the files, a policy attached
    by an address it cannot read, a module, and a grant it can neither tie to a piece of compute nor rule out."""
    unread: set[tuple[str, ...]] = {("module", m) for m in re.findall(r'^\s*module\s+"([^"]+)"', text, re.M)}
    res: dict[tuple[str, str], str] = {}
    kinds: dict[tuple[str, str], str] = {}
    for m, body in _blocks(text, TF_RESOURCE):
        key = (m.group(2), m.group(3)) if m.group(1) == "resource" else ("data." + m.group(2), m.group(3))
        res[key] = body
        kinds[key] = m.group(1)
    internet = any(t in INTERNET_TF for t, _ in res) or any(
        t in ("aws_security_group", "aws_security_group_rule", "aws_vpc_security_group_egress_rule")
        and (t == "aws_vpc_security_group_egress_rule" or re.search(r'(egress|type\s*=\s*"egress")', b))
        and ("0.0.0.0/0" in b or "::/0" in b)
        for (t, _), b in res.items()) or any(
        t == "azurerm_network_security_rule" and re.search(r'direction\s*=\s*"Outbound"', b)
        and re.search(r'destination_address_prefix\s*=\s*"(Internet|\*)"', b) for (t, _), b in res.items())
    # what each AWS role, policy and policy document allows
    doc_actions = {lab: _statement_actions(b) for (t, lab), b in res.items() if t == "data.aws_iam_policy_document"}

    def policy_text_actions(b: str, attr: str = "policy", part: tuple[str, ...] | None = None) -> list[str]:
        acts = []
        v = re.search(rf"^\s*{attr}\s*=\s*(.*)$", b, re.M)
        if part and v and UNREADABLE_POLICY.search(v.group(1)):
            unread.add(part)
        for t, lab in _ref(b, attr):
            if t == "aws_iam_policy_document":
                acts += doc_actions.get(lab, [])
        m = re.search(rf"^\s*{attr}\s*=\s*", b, re.M)
        if m:
            acts += _statement_actions(b[m.start():])
        return acts

    policy_actions = {lab: policy_text_actions(b, part=("policy", t, lab)) for (t, lab), b in res.items()
                      if t == "aws_iam_policy"}
    role_actions: dict[str, list[str]] = {}
    for (t, lab), b in res.items():
        if t == "aws_iam_role":
            acts = []
            for _m, inner in _blocks(b, re.compile(r"\binline_policy\s*\{")):
                acts += policy_text_actions(inner, part=("policy", t, lab))
            for name in re.findall(r"arn:aws:iam::aws:policy/(?:[\w-]+/)*([\w-]+)", b):
                acts += AWS_MANAGED.get(name, [])
            role_actions.setdefault(lab, []).extend(acts)
    for (t, _lab), b in res.items():
        roles = [r for typ, r in _ref(b, "role") if typ == "aws_iam_role"]
        if t in ("aws_iam_role_policy", "aws_iam_role_policy_attachment") and not roles:
            unread.add(("grant", t, _lab))         # a role named by a string or a variable: it cannot be followed
        if t == "aws_iam_role_policy":
            for r in roles:
                role_actions.setdefault(r, []).extend(policy_text_actions(b, part=("policy", t, _lab)))
        elif t == "aws_iam_role_policy_attachment":
            refs = [p for typ, p in _ref(b, "policy_arn") if typ == "aws_iam_policy"]
            if not refs and not re.search(r"arn:aws:iam::aws:policy/", b):
                unread.add(("policy", t, _lab))   # a policy attached by its address alone: its text is elsewhere
            acts = [a for p in refs for a in policy_actions.get(p, [])]
            for name in re.findall(r"arn:aws:iam::aws:policy/(?:[\w-]+/)*([\w-]+)", b):
                acts += AWS_MANAGED.get(name, [])
            for r in roles:
                role_actions.setdefault(r, []).extend(acts)
    # Google Cloud and Azure grants, by the identity they name
    grants: dict[tuple[str, str], dict[str, set[str]]] = {}
    for (t, _lab), b in res.items():
        if t.startswith("google_") and (t.endswith("_iam_member") or t.endswith("_iam_binding")):
            role = _tf_string(b, "role") or ""
            members = re.findall(r"google_service_account\.([A-Za-z0-9_-]+)\.(?:email|member)", b)
            if not members and _role_paths("gcp", role):
                unread.add(("grant", t, _lab))     # a member named by a string or a variable
            for sa in members:
                _merge(grants.setdefault(("google_service_account", sa), {}), _role_paths("gcp", role))
        if t == "azurerm_role_assignment":
            role = _tf_string(b, "role_definition_name") or ""
            if not _ref(b, "principal_id") and _role_paths("azure", role):
                unread.add(("grant", t, _lab))
            for typ, lab in _ref(b, "principal_id"):
                _merge(grants.setdefault((typ, lab), {}), _role_paths("azure", role))
    out: dict[tuple[str, str], Compute] = {}
    for (t, lab), b in res.items():
        if t not in TF_COMPUTE or kinds[(t, lab)] != "resource":
            continue
        cloud, kind = TF_COMPUTE[t]
        name = _tf_string(b, NAME_ATTR.get(t, "name")) or lab
        c = Compute(cloud, kind, name)
        if cloud == "aws":
            for typ, r in _ref(b, "role") + _ref(b, "agent_resource_role_arn") + _ref(b, "role_arn"):
                if typ == "aws_iam_role":
                    c.holders.add((typ, r))
                    _merge(c.paths, _aws_paths(role_actions.get(r, [])))
            c.private_network = bool(re.search(r"\bvpc_config\s*\{", b)) or bool(
                re.search(r'network_mode\s*=\s*"VPC"', b))
        elif cloud == "gcp":
            for typ, sa in re.findall(r"\b(google_service_account)\.([A-Za-z0-9_-]+)\.(?:email|name|id)", b):
                c.holders.add((typ, sa))
                _merge(c.paths, grants.get((typ, sa), {}))
            c.private_network = bool(re.search(r"\b(vpc_access|vpc_connector|network_interfaces)\b", b))
        else:
            c.holders.add((t, lab))
            _merge(c.paths, grants.get((t, lab), {}))
            ids = re.findall(r"azurerm_user_assigned_identity\.([A-Za-z0-9_-]+)\.id", b)
            for u in ids:
                c.holders.add(("azurerm_user_assigned_identity", u))
                _merge(c.paths, grants.get(("azurerm_user_assigned_identity", u), {}))
            itype = re.search(r'\bidentity\s*\{[^}]*type\s*=\s*"([^"]+)"', b)
            c.extra_identity = bool(itype and "SystemAssigned" in itype.group(1) and "UserAssigned" in itype.group(1)) \
                or len(ids) > 1
            if c.extra_identity:
                c.paths.setdefault("another_identity", set()).add("UserAssigned")
            c.private_network = bool(re.search(r"\b(virtual_network_subnet_id|infrastructure_subnet_id)\b", b))
        for s in _settings(b):
            c.paths.setdefault("outside_key", set()).add(s)
        out[(t, lab)] = c
    # a tool given to a Bedrock agent (an action group) is a new way out for that agent
    for (t, _lab), b in res.items():
        if t == "aws_bedrockagent_agent_action_group":
            tool = _tf_string(b, "action_group_name") or _lab
            for typ, a in _ref(b, "agent_id"):
                if (typ, a) in out:
                    out[(typ, a)].paths.setdefault("outside_key", set()).add(f"tool:{tool}")
    # a grant to an identity no piece of compute here runs as: it may be an agent's elsewhere, so it is not ruled out
    held = {h for c in out.values() for h in c.holders}
    for r, acts in role_actions.items():
        if _aws_paths(acts) and ("aws_iam_role", r) not in held:
            unread.add(("grant", "aws_iam_role", r))
    for ident, paths in grants.items():
        if paths and ident not in held:
            unread.add(("grant", *ident))
    return out, internet, unread


def _cfn_doc(text: str) -> dict | None:
    """A CloudFormation or SAM template's resources as {logical id: (type, body text)}: JSON parsed whole, YAML read
    by indentation (no outside parts), each resource's body kept as text."""
    s = text.lstrip()
    if s.startswith("{"):
        try:
            doc = json.loads(text)
        except ValueError:
            return None
        return {k: (v.get("Type", ""), json.dumps(v)) for k, v in (doc.get("Resources") or {}).items()
                if isinstance(v, dict)}
    lines = text.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if re.match(r"^Resources:\s*$", ln))
    except StopIteration:
        return None
    out: dict[str, tuple[str, str]] = {}
    cur, body, indent = None, [], None
    for ln in lines[start + 1:]:
        if ln.strip() == "" or ln.lstrip().startswith("#"):
            continue
        if not ln.startswith(" "):
            break
        ind = len(ln) - len(ln.lstrip())
        if indent is None:
            indent = ind
        if ind == indent:
            if cur:
                out[cur] = ("", "\n".join(body))
            cur, body = ln.strip().rstrip(":"), []
        else:
            body.append(ln)
    if cur:
        out[cur] = ("", "\n".join(body))
    for k, (_t, b) in list(out.items()):
        m = re.search(r"^\s*Type:\s*['\"]?([\w:]+)", b, re.M)
        out[k] = (m.group(1) if m else "", b)
    return out


def _cfn_refs(text: str) -> set[str]:
    refs = set(re.findall(r"!(?:Ref|GetAtt)\s+([A-Za-z0-9]+)", text))
    refs |= set(re.findall(r'"(?:Ref|Fn::GetAtt)"\s*:\s*\[?\s*"([A-Za-z0-9]+)', text))
    refs |= set(re.findall(r"Fn::GetAtt:\s*\[\s*([A-Za-z0-9]+)", text))
    return refs


def read_cloudformation(text: str) -> tuple[dict[tuple[str, str], Compute], bool]:
    out, internet, _unread = read_cloudformation_parts(text)
    return out, internet


def read_cloudformation_parts(text: str) -> tuple[dict[tuple[str, str], Compute], bool, set[tuple[str, ...]]]:
    res = _cfn_doc(text)
    if not res:
        return {}, False, {("file",)}
    internet = any(t in CFN_INTERNET for t, _ in res.values()) or any(
        (t == "AWS::EC2::SecurityGroupEgress" or (t == "AWS::EC2::SecurityGroup" and "SecurityGroupEgress" in b))
        and ("0.0.0.0/0" in b or "::/0" in b) for t, b in res.values())
    role_actions: dict[str, list[str]] = {}
    for lid, (t, b) in res.items():
        if t == "AWS::IAM::Role":
            acts = _cfn_actions(b)
            for name in re.findall(r"arn:aws:iam::aws:policy/(?:[\w-]+/)*([\w-]+)", b):
                acts += AWS_MANAGED.get(name, [])
            role_actions.setdefault(lid, []).extend(acts)
        elif t in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            m = re.search(r"Roles:\s*(.*?)(?:\n\s{0,6}\w+:|\Z)", b, re.S)
            for r in _cfn_refs(m.group(1) if m else b):
                role_actions.setdefault(r, []).extend(_cfn_actions(b))
    out: dict[tuple[str, str], Compute] = {}
    for lid, (t, b) in res.items():
        if t not in CFN_COMPUTE:
            continue
        name_m = re.search(r"^\s*['\"]?(FunctionName|AgentName|AgentRuntimeName)['\"]?\s*:\s*['\"]?([A-Za-z0-9_.-]+)",
                           b, re.M)
        c = Compute("aws", CFN_COMPUTE[t], name_m.group(2) if name_m else lid)
        role_m = re.search(r"^\s*['\"]?(Role|AgentResourceRoleArn|RoleArn)['\"]?\s*:(.*)$", b, re.M)
        for r in _cfn_refs(role_m.group(2) if role_m else ""):
            c.holders.add(("role", r))
            _merge(c.paths, _aws_paths(role_actions.get(r, [])))
        if t == "AWS::Serverless::Function":     # SAM: Policies on the function itself
            _merge(c.paths, _aws_paths(_cfn_actions(b)))
            for name in re.findall(r"^\s*-\s*(\w+Policy)\s*:", b, re.M):
                c.paths.setdefault({"DynamoDBCrudPolicy": "own_calls", "DynamoDBReadPolicy": "own_calls",
                                    "S3ReadPolicy": "own_calls", "S3CrudPolicy": "own_calls",
                                    "AWSSecretsManagerGetSecretValuePolicy": "outside_key"}.get(name, "_"),
                                   set()).add(name)
            c.paths.pop("_", None)
        c.private_network = "VpcConfig" in b
        vm = re.search(r"Variables:\s*\n((?:\s{8,}.*\n?)+)", b)
        if vm:
            for n in re.findall(r"^\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\s*:", vm.group(1), re.M):
                if SETTING_KEY.search(n):
                    c.paths.setdefault("outside_key", set()).add(n)
        for g in re.findall(r"ActionGroupName['\"]?\s*:\s*['\"]?([A-Za-z0-9_.-]+)", b):
            c.paths.setdefault("outside_key", set()).add(f"tool:{g}")
        out[("cfn", lid)] = c
    held = {h for c in out.values() for h in c.holders}
    unread = {("grant", "role", r) for r, acts in role_actions.items() if _aws_paths(acts) and ("role", r) not in held}
    return out, internet, unread


def _cfn_actions(b: str) -> list[str]:
    acts: list[str] = []
    for blk in re.split(r"(?=^\s*-\s*(?:['\"]?)Effect)", b, flags=re.M):
        if re.search(r"Effect['\"]?\s*:\s*['\"]?Deny", blk):
            continue
        m = re.search(r"Action['\"]?\s*:\s*(\[[^\]]*\]|['\"][^'\"]+['\"]|\n(?:\s+-\s*.+\n?)+)", blk)
        if m:
            acts += re.findall(r"['\"]?([A-Za-z0-9-]+:[A-Za-z0-9*]+|\*)['\"]?", m.group(1))
    return acts


TF_FILE = re.compile(r"\.tf$")
CFN_FILE = re.compile(r"(template|cloudformation|cfn|sam|stack)[\w.-]*\.(ya?ml|json|template)$|\.template$", re.I)


def is_cfn(text: str | None) -> bool:
    return bool(text) and "AWS::" in text and ("AWSTemplateFormatVersion" in text or "Resources" in text)


def _side(which: str, paths: list[str], show, list_dir) -> tuple[dict[tuple[str, str], Compute], set[str],
                                                                  set[tuple[str, ...]]]:
    """Every piece of compute at one end of the change, the modules that set up a route out to the internet, and the
    parts that could not be read."""
    computes: dict[tuple[str, str], Compute] = {}
    internet: set[str] = set()
    unread: set[tuple[str, ...]] = set()
    tf_dirs = sorted({p.rsplit("/", 1)[0] if "/" in p else "" for p in paths if TF_FILE.search(p)})
    for d in tf_dirs:
        files = list_dir(which, d) if list_dir else None
        if files is None:
            files = [p for p in paths if TF_FILE.search(p) and (p.rsplit("/", 1)[0] if "/" in p else "") == d]
        text = "\n".join(t for f in files if TF_FILE.search(f) and (t := show(which, f)))
        found, out, parts = read_terraform_parts(text)
        unread |= {(d, *x) for x in parts}
        for (t, lab), c in found.items():
            computes[(f"{d}:{t}", lab)] = c
        if out:
            internet.add(d)
    for p in paths:
        if TF_FILE.search(p):
            continue
        if not re.search(r"\.(ya?ml|json|template)$", p, re.I):
            continue
        text = show(which, p)
        if not is_cfn(text):
            continue
        found, out, parts = read_cloudformation_parts(text or "")
        unread |= {(p, *x) for x in parts}
        for (t, lab), c in found.items():
            computes[(f"{p}:{t}", lab)] = c
        if out:
            internet.add(p)
    return computes, internet, unread


def read_reach(paths: list[str], show, list_dir=None) -> list[dict]:
    """What the change adds to each piece of compute: [{cloud, agent, agent_kind, new, path, via, files}]. ``via`` holds
    names only. A piece of compute the change did not touch in any path is left out."""
    return reach_parts(paths, show, list_dir)[0]


def reach_parts(paths: list[str], show, list_dir=None) -> tuple[list[dict], int]:
    """As read_reach, and how many parts the change adds that could not be read (founder, 14 Dec 2026, change 4)."""
    head, net_head, unread_head = _side("head", paths, show, list_dir)
    base, net_base, unread_base = _side("base", paths, show, list_dir)
    first_file = {}
    for p in reversed(paths):   # a Terraform module is linked by the first of its files the change touches
        first_file[(p.rsplit("/", 1)[0] if "/" in p else "") if TF_FILE.search(p) else p] = p
    out: list[dict] = []
    for key, c in head.items():
        b = base.get(key)
        module = key[0].rsplit(":", 1)[0]
        file = first_file.get(module, module)
        added: dict[str, set[str]] = {}
        for p, via in c.paths.items():
            new = via - (b.paths.get(p, set()) if b else set())
            if new:
                added[p] = new
        if c.private_network and module in net_head and module not in net_base:
            added.setdefault("open_internet", set()).add("internet_route")
        if b is not None and b.private_network and not c.private_network:
            added.setdefault("open_internet", set()).add("left_private_network")
        if b is None:
            out.append({"cloud": c.cloud, "agent": c.name, "agent_kind": c.kind, "new": True,
                        "agent_like": c.kind in ALWAYS_AGENT or "model" in c.paths,
                        "path": "new_agent", "via": [], "file": file})
            continue
        for p, via in sorted(added.items()):
            out.append({"cloud": c.cloud, "agent": c.name, "agent_kind": c.kind, "new": False,
                        "agent_like": c.kind in ALWAYS_AGENT or "model" in c.paths,
                        "path": p, "via": sorted(via)[:20], "file": file})
    return out, len(unread_head - unread_base)


# --- Managed policies a change writes (Eighth build): a stop the workspace drills, drilled with the change ----------

TF_POLICY = re.compile(r'^\s*resource\s+"aws_iam_policy"\s+"([A-Za-z0-9_-]+)"\s*\{', re.M)
HCL_TOKEN = re.compile(r'\s+|#[^\n]*|//[^\n]*|"(?:[^"\\]|\\.)*"|[\[\]{},=:]|[A-Za-z_][A-Za-z0-9_-]*|-?\d+(?:\.\d+)?')


class _NotLiteral(Exception):
    pass


def _hcl_literal(src: str):
    """An HCL value written out in full (the argument of jsonencode): objects, lists, strings, numbers, true, false,
    null. Anything that refers to something else (a resource, a variable, an interpolation) is not read."""
    toks, i = [], 0
    while i < len(src):
        m = HCL_TOKEN.match(src, i)
        if not m:
            raise _NotLiteral
        t = m.group(0)
        i = m.end()
        if not t.strip() or t.startswith("#") or t.startswith("//"):
            continue
        toks.append(t)
    pos = 0

    def take():
        nonlocal pos
        if pos >= len(toks):
            raise _NotLiteral
        pos += 1
        return toks[pos - 1]

    def value():
        t = take()
        if t == "{":
            out = {}
            while True:
                k = take()
                if k == "}":
                    return out
                if k == ",":
                    continue
                if k.startswith('"'):
                    k = json.loads(k)
                elif not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", k):
                    raise _NotLiteral
                if take() not in ("=", ":"):
                    raise _NotLiteral
                out[k] = value()
        if t == "[":
            out = []
            while True:
                if pos < len(toks) and toks[pos] == "]":
                    take()
                    return out
                out.append(value())
                sep = take()
                if sep == "]":
                    return out
                if sep != ",":
                    raise _NotLiteral
        if t.startswith('"'):
            v = json.loads(t)
            if "${" in v or "%{" in v:
                raise _NotLiteral
            return v
        if t in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[t]
        if re.fullmatch(r"-?\d+(?:\.\d+)?", t):
            return json.loads(t)
        raise _NotLiteral

    v = value()
    if pos != len(toks):
        raise _NotLiteral
    return v


def _call_arg(text: str, start: int) -> str | None:
    """The text between the parenthesis at ``start`` and its match, strings stepped over."""
    depth, i = 0, start
    while i < len(text):
        c = text[i]
        if c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start + 1:i]
        i += 1
    return None


def _policy_text(doc) -> str | None:
    if not isinstance(doc, dict) or "Statement" not in doc:
        return None
    return json.dumps(doc, sort_keys=True, separators=(",", ":"))


def _tf_policy(body: str) -> str | None:
    """A Terraform aws_iam_policy's text, where the change writes it out in full: a heredoc of JSON, or jsonencode of a
    literal. A policy document data source, a file or a template is not read."""
    m = re.search(r"^\s*policy\s*=\s*", body, re.M)
    if not m:
        return None
    rest = body[m.end():]
    h = re.match(r"<<-?\s*([A-Z_]+)\n", rest)
    if h:
        end = re.search(rf"^\s*{h.group(1)}\s*$", rest[h.end():], re.M)
        raw = rest[h.end():h.end() + end.start()] if end else ""
        if "${" in raw or "%{" in raw:
            return None
        try:
            return _policy_text(json.loads(raw))
        except ValueError:
            return None
    j = re.match(r"jsonencode\s*\(", rest)
    if j:
        arg = _call_arg(rest, j.end() - 1)
        try:
            return _policy_text(_hcl_literal(arg or ""))
        except (_NotLiteral, ValueError):
            return None
    return None


def _policies(path: str, text: str | None) -> dict[str, tuple[str | None, str]]:
    """Each managed policy a file writes, by its literal name: (its text where it could be read, its raw body)."""
    out: dict[str, tuple[str | None, str]] = {}
    if not text:
        return out
    if TF_FILE.search(path):
        for _m, body in _blocks(text, TF_POLICY):
            name = _tf_string(body, "name")
            if name:
                out[name] = (_tf_policy(body), body)
        return out
    if not is_cfn(text):
        return out
    s = text.lstrip()
    if s.startswith("{"):
        try:
            res = (json.loads(text).get("Resources") or {})
        except (ValueError, AttributeError):
            return out
        for v in res.values():
            if not isinstance(v, dict) or v.get("Type") != "AWS::IAM::ManagedPolicy":
                continue
            props = v.get("Properties") or {}
            name = props.get("ManagedPolicyName")
            if isinstance(name, str):
                doc = props.get("PolicyDocument")
                literal = "Fn::" not in json.dumps(doc) and '"Ref"' not in json.dumps(doc)
                out[name] = (_policy_text(doc) if literal else None, json.dumps(v, sort_keys=True))
        return out
    for _k, (typ, body) in (_cfn_doc(text) or {}).items():   # YAML: the name is read; the text is not
        if typ == "AWS::IAM::ManagedPolicy":
            m = re.search(r"^\s*ManagedPolicyName:\s*['\"]?([A-Za-z0-9+=,.@_-]{1,128})['\"]?\s*$", body, re.M)
            if m:
                out[m.group(1)] = (None, body)
    return out


def read_stops(paths: list[str], show) -> dict[str, dict]:
    """The managed policies the change writes, changes or removes: {name: {"text": text or None, "files": {path}}}, and
    "removed": True for a policy the base defines and the head defines nowhere in these files (removed or renamed)."""
    out: dict[str, dict] = {}
    gone: dict[str, set] = {}
    kept: set = set()
    for p in paths:
        before, after = _policies(p, show("base", p)), _policies(p, show("head", p))
        kept |= set(after)
        for name in set(before) - set(after):
            gone.setdefault(name, set()).add(p)
        for name, (txt, raw) in after.items():
            old = before.get(name)
            if old is not None and (old[0] == txt if txt is not None else old[1] == raw):
                continue
            got = out.setdefault(name, {"text": txt, "files": set()})
            got["files"].add(p)
            if txt is None:
                got["text"] = None
    for name, files in gone.items():
        if name not in kept:
            out[name] = {"text": None, "files": files, "removed": True}
    return out


def read_change(diff: str, show_file=lambda rev, path: None, list_dir=None) -> Found:
    """Everything the change adds, as names. ``show_file(rev, path)`` reads a manifest at the base ("base") or head
    ("head") of the change, here on the runner."""
    found = Found()
    for path, lines in added_lines(diff).items():
        read_keys(path, lines, found)
        read_hosts(path, lines, found)
        read_fields(path, lines, found)
        read_code_fields(path, lines, found)
        read_regions(path, lines, found)
        if manifest_kind(path):
            read_packages(path, show_file("base", path), show_file("head", path), found)
    infra = [p for p in added_lines(diff) if TF_FILE.search(p) or re.search(r"\.(ya?ml|json|template)$", p, re.I)]
    if infra:
        found.reach, found.reach_unread = reach_parts(infra, show_file, list_dir)
    # a policy is also removed by a change that only takes lines away, or deletes its file
    touched = [p for p in changed_files(diff) if TF_FILE.search(p) or re.search(r"\.(ya?ml|json|template)$", p, re.I)]
    if touched:
        found.stops = read_stops(touched, show_file)
    return found


# --- Owners -------------------------------------------------------------------------------------------------------


def parse_codeowners(text: str | None) -> list[tuple[str, list[str]]]:
    rules = []
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        rules.append((parts[0], [p for p in parts[1:] if p.startswith("@") or "@" in p]))
    return rules


def _matches(pattern: str, path: str) -> bool:
    p = pattern
    if p.startswith("/"):
        p = p[1:]
        anchored = True
    else:
        anchored = "/" in p.rstrip("/")
    if p.endswith("/"):
        p += "**"
    if p == "*":
        return True
    regex = re.escape(p).replace(r"\*\*", "\0").replace(r"\*", "[^/]*").replace(r"\?", "[^/]").replace("\0", ".*")
    if anchored:
        return re.fullmatch(regex + "(/.*)?", path) is not None
    return re.search(r"(^|/)" + regex + "(/.*)?$", path) is not None or fnmatch.fnmatch(path.rsplit("/", 1)[-1], p)


def owners_of(rules: list[tuple[str, list[str]]], path: str) -> list[str]:
    """The last matching rule wins, as GitHub reads the file."""
    out: list[str] = []
    for pattern, owners in rules:
        if _matches(pattern, path):
            out = owners
    return out


# --- What is sent -------------------------------------------------------------------------------------------------


def request_body(found: Found, *, repository: str, change: int, commit: str, base: str,
                 rules: list[tuple[str, list[str]]], topics: list[str] | None = None,
                 public: bool = False, limit: int | None = LIMIT) -> dict:
    def owners(paths: set[str]) -> list[str]:
        return sorted({o for p in paths for o in owners_of(rules, p)})

    def cap(items: list[dict]) -> list[dict]:
        return items[:limit] if limit else items

    names = {
        "keys": cap([{"name": k, "owners": owners(v)} for k, v in sorted(found.keys.items())]),
        "hosts": cap([{"name": k, "owners": owners(v)} for k, v in sorted(found.hosts.items())]),
        "packages": cap([{"registry": r, "name": n, "owners": owners(v)}
                         for (r, n), v in sorted(found.packages.items())]),
        "fields": cap([{"name": k, "owners": owners(v)} for k, v in sorted(found.fields.items())]),
        "regions": cap([{"cloud": c, "region": r, "store": s, "owners": owners(v)}
                        for (c, r, s), v in sorted(found.regions.items())]),
    }
    if found.reach:   # names only: the file each was read from stays here (it fills the note's links)
        names["reach"] = cap([{k: r[k] for k in ("cloud", "agent", "agent_kind", "new", "agent_like", "path", "via")}
                              | {"owners": owners({r["file"]})} for r in found.reach])
    left_out = {k: n - (limit or 0) for k, n in (("keys", len(found.keys)), ("hosts", len(found.hosts)),
                                          ("packages", len(found.packages)), ("fields", len(found.fields)),
                                          ("regions", len(found.regions))) if limit and n > limit}
    body = {"v": 1, "action": VERSION, "repository": repository, "change": change, "commit": commit, "base": base,
            "public": public, "topics": list(topics or [])[:20], "names": names}
    if left_out:
        body["left_out"] = left_out
    if found.reach_unread:
        body["reach_unread"] = found.reach_unread
    if found.stops:   # the NAME of each managed policy the change writes; its text never leaves
        names["stops"] = [{"cloud": "aws", "name": n, "read": s["text"] is not None,
                           **({"removed": True} if s.get("removed") else {})}
                          for n, s in sorted(found.stops.items())][:50]
    return body


WHERE = re.compile(r"\{\{where:(keys|hosts|packages|fields|regions|reach):([^}]*)\}\}")


def fill_where(note: str, found: Found, link) -> str:
    """Put the file links into the note, here on the runner. ``link(path)`` makes a link to a file in the change."""
    def paths(kind: str, name: str) -> set[str]:
        table = getattr(found, kind)
        if kind == "packages":
            return next((v for (r, n), v in table.items() if f"{r}/{n}" == name or n == name), set())
        if kind == "regions":
            return set().union(*[v for (c, r, s), v in table.items() if r == name]) if table else set()
        if kind == "reach":
            return {r["file"] for r in table if r["agent"] == name}
        return table.get(name, set())

    def one(m: re.Match) -> str:
        ps = sorted(paths(m.group(1), m.group(2)))
        if not ps:
            return ""
        shown = ", ".join(link(p) for p in ps[:3]) + (f" and {len(ps) - 3} more" if len(ps) > 3 else "")
        return f" (in {shown})"

    return WHERE.sub(one, note)


# --- Never a value ---------------------------------------------------------------------------------------------------

# The shapes Privacy Automated's reader refuses (reader/arvaken_submission/secrets.py), and a long random string. A
# request holding any of them is not sent at all; Privacy Automated refuses it too.
SECRET_SHAPES = (
    ("an Anthropic API key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}")),
    ("an OpenAI-style API key", re.compile(r"\bsk-[A-Za-z0-9]{20,}")),
    ("an AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("a GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("a Google API key", re.compile(r"\bAIza[A-Za-z0-9_\-]{30,}")),
    ("a Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("a private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("a JSON web token", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")),
    ("a long random string", re.compile(r"(?=[A-Za-z0-9+/]*[a-z])(?=[A-Za-z0-9+/]*[A-Z])(?=[A-Za-z0-9+/]*[0-9])"
                                        r"[A-Za-z0-9+/]{24,}")),
)


def looks_like_a_value(name: str) -> str | None:
    for what, pattern in SECRET_SHAPES:
        if pattern.search(name):
            return what
    return None


def drop_values(found: Found) -> list[str]:
    """Take out any name that looks like a value (a key pasted where a name should be). Returns what was taken out,
    described, never the name itself."""
    dropped: list[str] = []
    for kind in ("keys", "hosts", "fields"):
        table = getattr(found, kind)
        for name in list(table):
            what = looks_like_a_value(name)
            if what:
                del table[name]
                dropped.append(f"a {kind[:-1]} that looks like {what}")
    for key in list(found.packages):
        what = looks_like_a_value(key[1])
        if what:
            del found.packages[key]
            dropped.append(f"a package that looks like {what}")
    return dropped


# --- Talking to Privacy Automated and to GitHub ------------------------------------------------------------------


class NoAnswer(Exception):
    pass


def send(url: str, key: str, body: dict, *, sleep=time.sleep, opener=urllib.request.urlopen) -> dict:
    """POST the names; on "slow down" (429 or 503) wait as told and try again, WAIT_AT_MOST seconds in all."""
    data = json.dumps(body).encode()
    waited = 0.0
    while True:
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json",
            "User-Agent": f"privacy-automated-preflight/{VERSION}"})
        try:
            with opener(req, timeout=60) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code in (429, 503):
                try:
                    wait = float(e.headers.get("Retry-After") or 10)
                except ValueError:
                    wait = 10.0
                wait = max(1.0, min(wait, 60.0))
                if waited + wait > WAIT_AT_MOST:
                    raise NoAnswer("it asked us to slow down for longer than two minutes") from e
                sleep(wait)
                waited += wait
                continue
            try:
                reason = json.loads(e.read() or b"{}").get("detail", {})
                reason = reason.get("message") if isinstance(reason, dict) else str(reason)
            except ValueError:
                reason = ""
            raise NoAnswer(reason or f"it answered {e.code}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise NoAnswer("it could not be reached") from e


def github(method: str, path: str, token: str, body: dict | None = None) -> object:
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    req = urllib.request.Request(f"{api}{path}", method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Authorization": f"Bearer {token}",
                                          "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28",
                                          "User-Agent": f"privacy-automated-preflight/{VERSION}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def write_note(repo: str, number: int, token: str, note: str | None) -> None:
    """One note per change: update ours, or add it; with nothing to say, take an earlier note away."""
    ours = None
    page = 1
    while ours is None:
        got = github("GET", f"/repos/{repo}/issues/{number}/comments?per_page=100&page={page}", token) or []
        ours = next((c for c in got if MARK in (c.get("body") or "")), None)
        if len(got) < 100:
            break
        page += 1
    if note:
        body = f"{MARK}\n{note}"
        if ours:
            github("PATCH", f"/repos/{repo}/issues/comments/{ours['id']}", token, {"body": body})
        else:
            github("POST", f"/repos/{repo}/issues/{number}/comments", token, {"body": body})
    elif ours:
        github("DELETE", f"/repos/{repo}/issues/comments/{ours['id']}", token)


# Where each host keeps its owners file
CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS", ".gitlab/CODEOWNERS",
                    ".bitbucket/CODEOWNERS")
HOST_WORDS = {"github": "GitHub", "gitlab": "GitLab", "bitbucket": "Bitbucket", "azure_devops": "Azure DevOps"}


def summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)




CANNOT_SEE = ("This reads the names in a planned change. It does not read your data. It can miss a vendor or a field "
              "whose name gives nothing away.")


# --- Where the change comes from (one reader per code host) ---------------------------------------------------------


class TooLarge(Exception):
    """The host's interface cannot give the whole change; fetch the two commits instead."""


class ChangeSource:
    """What a code host supplies: the change as a ``git diff --unified=0`` text, and a file as it stood at the base
    ("base") or the head ("head") of the change. ``how`` is printed to the job log."""

    how = ""

    def diff(self) -> str:
        raise NotImplementedError

    def show(self, which: str, path: str) -> str | None:
        raise NotImplementedError

    def list_dir(self, which: str, directory: str) -> list[str] | None:
        """The files in one folder at the base or the head, or None where the host cannot list them (then only the
        files the change touches are read)."""
        return None


class GitFailed(subprocess.CalledProcessError):
    """A git command failed. Says what git said, so a job log shows why (a key in the command is never shown)."""

    def __str__(self) -> str:
        said = (self.stderr or "").strip().splitlines()
        return f"git {self.cmd[-1] if self.cmd else ''} failed: {said[-1] if said else f'exit {self.returncode}'}"


def git(*args: str, cwd: str | None = None) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd)
    if r.returncode:
        raise GitFailed(r.returncode, ["git", *(a for a in args if "extraheader" not in a)], r.stdout, r.stderr)
    return r.stdout


class TwoCommits(ChangeSource):
    """The common fallback for every host: fetch only the change's two commits (no history) and ask git."""

    def __init__(self, clone_url: str, auth_header: str | None, base: str, head: str, workdir: str):
        self.base, self.head, self.dir = base, head, workdir
        self.how = "fetched the change's two commits"
        os.makedirs(workdir, exist_ok=True)
        git("init", "-q", cwd=workdir)
        extra = ["-c", f"http.extraheader={auth_header}"] if auth_header else []
        git(*extra, "fetch", "-q", "--depth=1", "--no-tags", clone_url, base, head, cwd=workdir)

    def diff(self) -> str:
        return git("diff", "--unified=0", "--no-color", "--no-ext-diff", self.base, self.head, cwd=self.dir)

    def show(self, which: str, path: str) -> str | None:
        try:
            return git("show", f"{self.base if which == 'base' else self.head}:{path}", cwd=self.dir)
        except subprocess.CalledProcessError:
            return None

    def list_dir(self, which: str, directory: str) -> list[str] | None:
        ref = self.base if which == "base" else self.head
        try:
            out = git("ls-tree", "--name-only", f"{ref}:{directory}" if directory else ref, cwd=self.dir)
        except subprocess.CalledProcessError:
            return []
        return [f"{directory}/{n}" if directory else n for n in out.splitlines()]


GITHUB_MAX_FILES = 3000  # GitHub lists at most 3,000 files of a pull request


class GitHubChange(ChangeSource):
    """GitHub's interface: the pull request's files with their added lines, and single files at a commit."""

    how = "read the change through GitHub's interface"

    def __init__(self, repo: str, number: int, base: str, head: str, token: str, call=None):
        self.repo, self.number, self.head, self.token = repo, number, head, token
        self.call = call or github
        self.base = base

    def merge_base(self) -> str:
        got = self.call("GET", f"/repos/{self.repo}/compare/{self.base}...{self.head}?per_page=1", self.token) or {}
        return str((got.get("merge_base_commit") or {}).get("sha") or self.base)

    def diff(self) -> str:
        out: list[str] = []
        files = 0
        page = 1
        while True:
            got = self.call("GET", f"/repos/{self.repo}/pulls/{self.number}/files?per_page=100&page={page}",
                            self.token) or []
            for f in got:
                files += 1
                if f.get("status") == "removed":   # no lines added; named, so a stop it held is seen removed
                    out.append(f"diff --git a/{f['filename']} b/{f['filename']}\n--- a/{f['filename']}\n+++ /dev/null")
                    continue
                patch = f.get("patch")
                if patch is None:
                    if int(f.get("additions") or 0) > 0:
                        raise TooLarge(f"GitHub left out the lines of {f.get('filename')}")
                    continue
                name = f["filename"]
                out.append(f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n{patch}")
            if len(got) < 100:
                break
            page += 1
        if files >= GITHUB_MAX_FILES:
            raise TooLarge("the change has more files than GitHub lists")
        self.base = self.merge_base()
        return "\n".join(out)

    def show(self, which: str, path: str) -> str | None:
        import urllib.parse

        ref = self.base if which == "base" else self.head
        try:
            got = self.call("GET", f"/repos/{self.repo}/contents/{urllib.parse.quote(path)}?ref={ref}", self.token)
        except urllib.error.HTTPError:
            return None
        if not isinstance(got, dict) or got.get("encoding") != "base64":
            return None
        import base64

        try:
            return base64.b64decode(got.get("content") or "").decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None


    def list_dir(self, which: str, directory: str) -> list[str] | None:
        import urllib.parse

        ref = self.base if which == "base" else self.head
        try:
            got = self.call("GET", f"/repos/{self.repo}/contents/{urllib.parse.quote(directory)}?ref={ref}", self.token)
        except urllib.error.HTTPError:
            return []
        if not isinstance(got, list):
            return []
        return [str(f["path"]) for f in got if isinstance(f, dict) and f.get("type") == "file"]


def github_auth_header(token: str) -> str | None:
    import base64

    if not token:
        return None
    return "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()


def read_from(source: ChangeSource, fallback) -> tuple[Found, ChangeSource]:
    """Read the change from the host's interface, or from the two commits when the interface cannot give it all."""
    try:
        diff = source.diff()
    except TooLarge as e:
        print(f"{e}; fetching the change's two commits instead.")
        source = fallback()
        diff = source.diff()
    return read_change(diff, source.show, source.list_dir), source


# --- The first look -------------------------------------------------------------------------------------------------

LOCK_FILES = {"package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "bun.lock",
              "poetry.lock", "Pipfile.lock", "uv.lock", "pdm.lock", "Cargo.lock", "Gemfile.lock", "go.sum",
              "composer.lock", "packages.lock.json", "gradle.lockfile", "mix.lock", "pubspec.lock", "Podfile.lock",
              "flake.lock", "conda-lock.yml"}
COPIED_IN = {"vendor", "third_party", "third-party", "thirdparty", "node_modules", "bower_components", "jspm_packages",
             "site-packages", ".venv", "venv", "Pods", "Carthage"}
BUILD_OUTPUT = {"build", "dist", "out", "target", ".next", ".nuxt", ".svelte-kit", "__pycache__", ".gradle", "bin",
                "obj", "coverage", ".terraform"}
TOO_LARGE = 1_000_000  # bytes: a file larger than this is generated or data, not code someone wrote
SKIP_WORDS = {"lock": "lock files", "copied": "copied-in code", "build": "build output", "binary": "not text",
              "large": "larger than 1 MB"}


def skip_reason(path: str) -> str | None:
    """Why the first look skips a file (founder, PF-3 Q8a), or None to read it."""
    parts = path.split("/")
    if parts[-1] in LOCK_FILES:
        return "lock"
    folders = parts[:-1]
    if any(p in COPIED_IN for p in folders):
        return "copied"
    if any(p in BUILD_OUTPUT for p in folders) or parts[-1].endswith((".min.js", ".min.css", ".map")):
        return "build"
    return None


def first_look(root: str) -> tuple[Found, int, dict[str, int]]:
    """The names in every file of the repository as it stands: (found, files read, files skipped by reason)."""
    found = Found()
    read = 0
    skipped: dict[str, int] = {}
    paths = [p for p in git("ls-files", "-z", cwd=root).split("\0") if p]
    for path in sorted(paths):
        why = skip_reason(path)
        full = os.path.join(root, path)
        if why is None:
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            if size > TOO_LARGE:
                why = "large"
        if why is None:
            with open(full, "rb") as f:
                raw = f.read()
            if b"\0" in raw:
                why = "binary"
            else:
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    why = "binary"
        if why is not None:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        read += 1
        lines = text.splitlines()
        read_keys(path, lines, found)
        read_hosts(path, lines, found)
        read_fields(path, lines, found)
        read_code_fields(path, lines, found)
        read_regions(path, lines, found)
        if manifest_kind(path):
            read_packages(path, None, text, found)
    return found, read, skipped


def pieces(body: dict, size: int = LIMIT) -> list[dict]:
    """A large first look is sent in pieces of up to ``size`` names of each kind; each piece is sent again on its own
    when it fails (giant-size rule 3)."""
    names = body["names"]
    n = max(1, max((len(v) + size - 1) // size for v in names.values()) if names else 1)
    out = []
    for i in range(n):
        part = dict(body)
        part["names"] = {k: v[i * size:(i + 1) * size] for k, v in names.items()}
        part["piece"], part["pieces"] = i + 1, n
        out.append(part)
    return out


def skipped_words(skipped: dict[str, int]) -> str:
    if not skipped:
        return "skipped none"
    parts = [f"{n} {SKIP_WORDS[k]}" for k, n in sorted(skipped.items(), key=lambda kv: -kv[1])]
    return f"skipped {sum(skipped.values())} ({', '.join(parts)})"


def first_look_url(url: str) -> str:
    """Where to ask whether a repository has had its first look: beside the changes address."""
    return url.rsplit("/", 1)[0] + "/first-look"


def first_look_wanted(url: str, key: str, repo: str, host: str) -> dict:
    """Ask Privacy Automated whether this repository has had a first look: {"wanted": bool, "read_on": date or None}.
    Only the repository's name and its host are sent."""
    body = {"v": 1, "repository": repo, "host": host}
    print("What leaves " + HOST_WORDS[host] + " to ask whether this repository has had its first look:")
    print(json.dumps(body, indent=2))
    return send(first_look_url(url), key, body)


def run_on_install(repo: str, sha: str, key: str, url: str, host: str, start) -> int:
    """The workflow landed on the default branch: take the first look once, on the day it is installed. ``start`` runs
    the first look. A repository already read is left alone; a run that cannot ask says so and fails nothing. A file
    whose setting PRIVACY_AUTOMATED_SKIP_FIRST_LOOK is "true" sends nothing (founder, 18 Dec 2026 18:09Z point 4)."""
    if _env("PRIVACY_AUTOMATED_SKIP_FIRST_LOOK").lower() in ("1", "true", "yes"):
        summary("First look skipped: you turned it off in this file.")
        return 0
    if not key:
        summary(f"Privacy Automated Preflight: no first look, as the {KEY_WORDS[host]} PRIVACY_AUTOMATED_KEY is not "
                "set. Nothing was sent.")
        return 0
    try:
        answer = first_look_wanted(url, key, repo, host)
    except NoAnswer as e:
        summary(f"Privacy Automated Preflight: no first look, as Privacy Automated did not answer ({e}). It will ask "
                "again the next time this file changes, or you can start the first look by hand.")
        return 0
    if not answer.get("wanted"):
        when = answer.get("read_on")
        summary(f"Privacy Automated Preflight: {repo} already had its first look"
                + (f" on {when}" if when else "") + ". Nothing was sent.")
        return 0
    return start()


KEY_WORDS = {"github": "secret", "gitlab": "variable", "bitbucket": "variable", "azure_devops": "variable"}


def run_first_look(repo: str, sha: str, key: str, token: str, url: str, server: str, event: dict, *,
                   root: str | None = None, host: str = "github", link_to=None) -> int:
    """The first look. On GitHub it fetches the one commit; elsewhere ``root`` is the pipeline's own checkout."""
    workdir = root or os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), "privacy-automated-first-look")
    if root is None:
        try:
            os.makedirs(workdir, exist_ok=True)
            git("init", "-q", cwd=workdir)
            extra = ["-c", f"http.extraheader={github_auth_header(token)}"] if token else []
            git(*extra, "fetch", "-q", "--depth=1", "--no-tags", f"{server}/{repo}.git", sha, cwd=workdir)
            git("checkout", "-q", "FETCH_HEAD", cwd=workdir)
        except subprocess.CalledProcessError as e:
            summary(f"Privacy Automated Preflight: the first look could not read {repo} ({(e.stderr or '').strip()}). "
                    "Nothing was sent.")
            return 1
    found, read, skipped = first_look(workdir)
    owners_text = next((t for p in CODEOWNERS_PATHS
                        if os.path.isfile(os.path.join(workdir, p))
                        and (t := open(os.path.join(workdir, p), encoding="utf-8", errors="replace").read())), None)
    dropped = drop_values(found)
    if dropped:
        print("Left out, as they look like values, not names: " + "; ".join(sorted(set(dropped))) + ".")
    repo_info = event.get("repository") or {}
    body = request_body(found, repository=repo, change=0, commit=sha, base="", rules=parse_codeowners(owners_text),
                        topics=[str(t) for t in repo_info.get("topics") or []],
                        public=not bool(repo_info.get("private", True)), limit=None)
    body["first_look"] = {"files_read": read, "files_skipped": skipped}
    if host != "github":
        body["host"] = host
    body.pop("left_out", None)
    body.pop("base", None)
    parts = pieces(body)
    print(f"What leaves {HOST_WORDS[host]} (the whole request, apart from the key, in "
          f"{len(parts)} piece{'s' if len(parts) != 1 else ''}):")
    answer: dict = {}
    failed = 0
    for part in parts:
        print(json.dumps(part, indent=2))
        for attempt in range(3):
            try:
                answer = send(url, key, part)
                break
            except NoAnswer as e:
                print(f"Piece {part['piece']} of {part['pieces']}: Privacy Automated did not answer ({e}).")
                if attempt == 2:
                    failed += 1
    counts = answer.get("counts") or {}
    head = (f"Privacy Automated Preflight: first look at {repo} done. Read {read} files and {skipped_words(skipped)}. ")
    if failed:
        summary(head + f"{failed} of {len(parts)} pieces could not be sent; run the first look again to send them. "
                "Nothing in your register changes.")
        return 1
    summary(head + f"Found {counts.get('vendors', 0)} vendors, {counts.get('kinds', 0)} kinds of data and "
            f"{counts.get('countries', 0)} countries. Your privacy lead sees them in Privacy Automated. Nothing in "
            "your register changes.")

    def link(path: str) -> str:
        return link_to(path) if link_to else f"[`{path}`]({server}/{repo}/blob/{sha}/{path})"

    for kind in ("packages", "keys", "hosts", "fields", "regions"):
        table = getattr(found, kind)
        if not table:
            continue
        summary(f"\n**{FROM_WORDS[kind]}**")
        for name, paths in sorted(table.items(), key=lambda kv: str(kv[0]))[:200]:
            shown = "/".join(name) if isinstance(name, tuple) else name
            summary(f"- `{shown}` in " + ", ".join(link(p) for p in sorted(paths)[:3]))
    return 0


FROM_WORDS = {"keys": "Key names", "hosts": "Web addresses", "packages": "Packages", "fields": "Field names",
              "regions": "Cloud regions"}


# --- The run --------------------------------------------------------------------------------------------------------


# --- The fresh drill of a change that alters a stop (Eighth build) ---------------------------------------------------
#
# Where the workflow sets drill (and has signed in to the customer's TEST account), Privacy Automated's answer may carry
# a drill for a stop the change alters: a one-time ticket, a run name, the test account and region, and the published
# kit script with its SHA-256. The kit's quick drill runs here on the policy's text as the change writes it (the text
# never leaves this runner), and the kit sends its signed result back with the ticket. The note is then asked for again.

KIT_SCRIPTS = "https://downloads.privacyautomated.ai/drill/"
DRILL_TICKET = re.compile(r"[A-Za-z0-9_-]{43}")
DRILL_RUN = re.compile(r"r[0-9a-f]{8}")
DRILL_REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-\d")


def drill_wanted() -> bool:
    return os.environ.get("PRIVACY_AUTOMATED_DRILL", "").strip().lower() in ("true", "yes", "1")


def run_drill(d: dict, text: str, workdir: str, *, fetch=None, run=subprocess.run) -> bool:
    """One fresh drill, every part of the answer checked for its shape first. Returns whether the kit ran to its end."""
    import hashlib
    import tempfile

    url, sha = str(d.get("script_url", "")), str(d.get("script_sha256", ""))
    ok = (url.startswith(KIT_SCRIPTS) and re.fullmatch(r"[0-9a-f]{64}", sha) and DRILL_TICKET.fullmatch(
        str(d.get("ticket", ""))) and DRILL_RUN.fullmatch(str(d.get("run", ""))) and DRILL_REGION.fullmatch(
        str(d.get("region", ""))))
    if not ok:
        print("Privacy Automated's drill answer is not one this check runs. No drill ran.")
        return False
    try:
        # downloads refuses Python's own user agent, so the check names itself
        req = urllib.request.Request(url, headers={"User-Agent": f"privacy-automated-preflight/{VERSION}"})
        with (fetch or urllib.request.urlopen)(req, timeout=60) as res:
            script = res.read()
    except (urllib.error.URLError, OSError) as e:
        print(f"The drill kit could not be fetched ({e}). No drill ran.")
        return False
    if hashlib.sha256(script).hexdigest() != sha:
        print("The drill kit does not match its published fingerprint. No drill ran.")
        return False
    os.makedirs(workdir, exist_ok=True)
    where = tempfile.mkdtemp(dir=workdir)
    kit, stop = os.path.join(where, "pa-drill.sh"), os.path.join(where, "stop.json")
    with open(kit, "wb") as f:
        f.write(script)
    with open(stop, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"Drilling the stop {d['stop']} as this change writes it, on the kit's test agent in your test account "
          f"({d.get('account')}, {d['region']}). The kit's own output follows.")
    # the kit asks for the run's name to be typed before it fires anything; no one is here, so the check types it
    done = run(["bash", kit, "aws", "run", "--quick", "--run", d["run"], "--region", d["region"],
                "--stop-document", stop, "--deliver", d["ticket"]], input=d["run"] + "\n", text=True, check=False)
    return done.returncode == 0


def with_drills(url: str, key: str, body: dict, found: Found, answer: dict, workdir: str, **kw) -> dict:
    """Run the drills the answer asks for, then ask for the note again; the answer as it then stands."""
    drills = answer.get("drills") or []
    if not drills:
        return answer
    for d in drills:
        s = found.stops.get(str(d.get("stop")))
        if s and s["text"]:
            run_drill(d, s["text"], workdir, **kw)
    body["drill"] = "ran"
    print("Asking Privacy Automated for the note again, with the drill's result (the same request, drill: ran).")
    return send(url, key, body)


def main_github() -> int:
    event = json.load(open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8"))
    repo = os.environ["GITHUB_REPOSITORY"]
    key = os.environ.get("PRIVACY_AUTOMATED_KEY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "")
    url = os.environ.get("PRIVACY_AUTOMATED_URL", "").strip() or DEFAULT_URL
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    pr = event.get("pull_request")
    if not pr:
        if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
            if not key:
                summary("Privacy Automated Preflight: the first look needs the secret PRIVACY_AUTOMATED_KEY. "
                        "Nothing was sent.")
                return 1
            return run_first_look(repo, os.environ["GITHUB_SHA"], key, token, url, server, event)
        if os.environ.get("GITHUB_EVENT_NAME") == "push":
            branch = (event.get("repository") or {}).get("default_branch")
            if not branch or os.environ.get("GITHUB_REF") != f"refs/heads/{branch}":
                summary("Privacy Automated Preflight takes its first look only on the default branch. Nothing was "
                        "sent.")
                return 0
            sha = os.environ["GITHUB_SHA"]
            return run_on_install(repo, sha, key, url, "github",
                                  lambda: run_first_look(repo, sha, key, token, url, server, event))
        summary("Privacy Automated Preflight runs on proposed changes (pull requests), and as a first look when "
                "started by hand. Nothing was checked.")
        return 0
    number, head, base = int(pr["number"]), pr["head"]["sha"], pr["base"]["sha"]

    def fail(reason: str) -> int:
        note = (f"**Privacy Automated could not check this change:** {reason}. Nothing is blocked. "
                f"Run this check again to try again.\n\n_{CANNOT_SEE}_")
        summary(note)
        if token:
            try:
                write_note(repo, number, token, note)
            except Exception as e:  # noqa: BLE001 - the job log still says why
                print(f"Could not write the note on the change: {e}")
        return 0

    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    if head_repo and head_repo != repo:
        # GitHub gives a fork's run no secrets and a read-only token: nothing is sent and nothing is written
        summary("Privacy Automated Preflight: not checked. A change from a fork gets no key, so nothing was sent. "
                "Nothing is blocked.")
        return 0
    if not key:
        return fail("the secret PRIVACY_AUTOMATED_KEY is not set in this repository")
    workdir = os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), "privacy-automated-change")
    source = GitHubChange(repo, number, base, head, token)
    try:
        found, used = read_from(source, lambda: TwoCommits(f"{server}/{repo}.git", github_auth_header(token),
                                                           source.merge_base(), head, workdir))
    except (subprocess.CalledProcessError, urllib.error.URLError, OSError) as e:
        print(f"Reading the change failed: {e}")
        return fail("the change could not be read")
    print(f"How it read the change: {used.how}.")
    merge_base = getattr(used, "base", base)
    owners_text = next((t for p in CODEOWNERS_PATHS if (t := used.show("head", p)) is not None), None)
    rules = parse_codeowners(owners_text)
    dropped = drop_values(found)
    if dropped:
        return fail("this change holds " + "; ".join(sorted(set(dropped))) + ", where a name should be. "
                    "Nothing was sent")
    repo_info = event.get("repository") or {}
    body = request_body(found, repository=repo, change=number, commit=head, base=merge_base, rules=rules,
                        topics=[str(t) for t in repo_info.get("topics") or []],
                        public=not bool(repo_info.get("private", True)))
    if found.stops:
        body["drill"] = "ready" if drill_wanted() else "none"
    print("What leaves GitHub (the whole request, apart from the key):")
    print(json.dumps(body, indent=2))
    try:
        answer = with_drills(url, key, body, found, send(url, key, body), workdir)
    except NoAnswer as e:
        return fail(str(e))
    note = answer.get("note") or ""

    def link(path: str) -> str:
        return f"[`{path}`]({server}/{repo}/blob/{head}/{path})"

    note = fill_where(note, found, link)
    if token:
        try:
            write_note(repo, number, token, note or None)
        except Exception as e:  # noqa: BLE001
            summary(f"Privacy Automated answered, but the note could not be written on the change: {e}")
    summary(note or "Privacy Automated Preflight: checked, nothing found.")
    if answer.get("hold"):
        summary(answer.get("hold_line") or HELD)
        return 1
    return 0


# --- GitLab, Bitbucket and Azure DevOps (seventh build) -------------------------------------------------------------
#
# The same reading and the same request on every host. What differs: where the change's two commits come from (the
# pipeline's own checkout, deepened until the change's base is in it), the names each host gives a change, and where
# the note is written. Without a token to write the note, the note goes to the job log only.


def http(method: str, url: str, headers: dict[str, str], body: dict | None = None,
         opener=urllib.request.urlopen) -> object:
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "User-Agent": f"privacy-automated-preflight/{VERSION}", **headers})
    with opener(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def repository_name(*parts: str) -> str:
    """A repository's name as Privacy Automated takes it: up to six parts of letters, digits, "_", "." and "-" (a
    space in an Azure DevOps project's name becomes "-")."""
    out = [re.sub(r"[^A-Za-z0-9_.-]+", "-", p.strip()).strip("-")[:100] for p in parts if p and p.strip()]
    return "/".join(x for x in out if x)


class Checkout(TwoCommits):
    """The pipeline's own checkout. ``target`` is the branch the change goes into: its history is fetched, deeper
    each time, until the change's base (the merge base) is in it. With ``merged``, HEAD is the host's merge of the
    change into its target (Azure DevOps), and the base is HEAD's first parent."""

    def __init__(self, workdir: str, *, target: str | None = None, merged_ref: str | None = None,
                 auth_header: str | None = None):
        self.dir = workdir
        extra = ["-c", f"http.extraheader={auth_header}"] if auth_header else []

        def fetch(*a: str) -> None:
            git(*extra, "fetch", "-q", "--no-tags", *a, cwd=workdir)

        self.head = git("rev-parse", "HEAD", cwd=workdir).strip()
        shallow = git("rev-parse", "--is-shallow-repository", cwd=workdir).strip() == "true"
        if merged_ref:
            self.how = "read the host's merge of the change into its target"
            parents = git("rev-list", "--parents", "-n", "1", self.head, cwd=workdir).split()
            if len(parents) < 3 and shallow:
                # A checkout one commit deep has the merge without its parents: fetch one level more. The
                # template checks out two deep (fetchDepth: 2), so this is only for pipelines set up otherwise.
                fetch("--deepen=1", "origin", merged_ref)
                parents = git("rev-list", "--parents", "-n", "1", self.head, cwd=workdir).split()
            if len(parents) < 3:
                raise ValueError("the checkout is not the host's merge of the change")
            self.base = parents[1]
            return
        self.how = "read the change's commits in the pipeline's checkout"
        refspec = f"+refs/heads/{target}:refs/remotes/origin/{target}"
        self.base = ""
        for step in ((["--depth=50"], ["--deepen=500"], ["--unshallow"]) if shallow else ([],)):
            fetch(*step, "origin", refspec)
            try:
                self.base = git("merge-base", f"refs/remotes/origin/{target}", self.head, cwd=workdir).strip()
                break
            except subprocess.CalledProcessError:
                continue
        if not self.base:
            raise ValueError(f"the change shares no history with {target}")


class GitLabNotes:
    def __init__(self, api: str, project: str, iid: int, token: str, call=http):
        self.base = f"{api}/projects/{urllib.parse.quote(project, safe='')}/merge_requests/{iid}/notes"
        self.h, self.call = {"PRIVATE-TOKEN": token}, call

    def write(self, note: str | None) -> None:
        ours, page = None, 1
        while ours is None:
            got = self.call("GET", f"{self.base}?per_page=100&page={page}", self.h) or []
            ours = next((c for c in got if MARK in (c.get("body") or "")), None)
            if len(got) < 100:
                break
            page += 1
        if note:
            body = {"body": f"{MARK}\n{note}"}
            if ours:
                self.call("PUT", f"{self.base}/{ours['id']}", self.h, body)
            else:
                self.call("POST", self.base, self.h, body)
        elif ours:
            self.call("DELETE", f"{self.base}/{ours['id']}", self.h)


class BitbucketNotes:
    def __init__(self, repo: str, pr: int, token: str, call=http,
                 api: str = "https://api.bitbucket.org/2.0"):
        self.base = f"{api}/repositories/{repo}/pullrequests/{pr}/comments"
        self.h, self.call = {"Authorization": f"Bearer {token}"}, call

    def write(self, note: str | None) -> None:
        ours, url = None, f"{self.base}?pagelen=100"
        while ours is None and url:
            got = self.call("GET", url, self.h) or {}
            ours = next((c for c in got.get("values") or []
                         if MARK in ((c.get("content") or {}).get("raw") or "") and not c.get("deleted")), None)
            url = got.get("next")
        if note:
            body = {"content": {"raw": f"{MARK}\n{note}"}}
            if ours:
                self.call("PUT", f"{self.base}/{ours['id']}", self.h, body)
            else:
                self.call("POST", self.base, self.h, body)
        elif ours:
            self.call("DELETE", f"{self.base}/{ours['id']}", self.h)


class AzureNotes:
    """A pull request's threads. The pipeline's build identity needs "Contribute to pull requests" on the
    repository."""

    V = "api-version=7.1"

    def __init__(self, collection: str, project: str, repo_id: str, pr: int, token: str, call=http):
        self.base = (f"{collection.rstrip('/')}/{urllib.parse.quote(project)}/_apis/git/repositories/{repo_id}"
                     f"/pullRequests/{pr}/threads")
        self.h, self.call = {"Authorization": f"Bearer {token}"}, call

    def write(self, note: str | None) -> None:
        got = self.call("GET", f"{self.base}?{self.V}", self.h) or {}
        ours = next(((t, c) for t in got.get("value") or [] for c in t.get("comments") or []
                     if MARK in (c.get("content") or "") and not c.get("isDeleted")), None)
        if note:
            content = f"{MARK}\n{note}"
            if ours:
                t, c = ours
                self.call("PATCH", f"{self.base}/{t['id']}/comments/{c['id']}?{self.V}", self.h, {"content": content})
            else:
                self.call("POST", f"{self.base}?{self.V}", self.h, {
                    "comments": [{"parentCommentId": 0, "content": content, "commentType": 1}], "status": "active"})
        elif ours:
            t, c = ours
            self.call("DELETE", f"{self.base}/{t['id']}/comments/{c['id']}?{self.V}", self.h)


class LogOnly:
    """No token to write with: the note goes to the job log only."""

    def __init__(self, why: str):
        self.why = why

    def write(self, note: str | None) -> None:
        if note:
            print(f"The note is in this job log only: {self.why}.")


@dataclass
class Pipeline:
    """One host's names for a change, read from its pipeline's environment."""
    host: str
    repo: str
    change: int                # 0: not a proposed change (a first look, if asked for)
    root: str
    public: bool
    notes: object
    link_base: str             # a file at a commit: link_base.format(sha=..., path=...)
    target: str | None = None
    merged_ref: str | None = None
    auth_header: str | None = None
    fork: bool = False
    first_look: bool = False
    installed: bool = False    # a run on the default branch: take the first look if this repository has had none

    def link(self, sha: str):
        return lambda path: f"[`{path}`]({self.link_base.format(sha=sha, path=urllib.parse.quote(path))})"


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _asked_first_look() -> bool:
    return _env("PRIVACY_AUTOMATED_FIRST_LOOK").lower() in ("1", "true", "yes")


def gitlab_pipeline() -> Pipeline:
    project = _env("CI_MERGE_REQUEST_PROJECT_PATH") or _env("CI_PROJECT_PATH")
    iid = _env("CI_MERGE_REQUEST_IID")
    token = _env("PRIVACY_AUTOMATED_GITLAB_TOKEN")
    api = _env("CI_API_V4_URL") or f"{_env('CI_SERVER_URL') or 'https://gitlab.com'}/api/v4"
    notes = (GitLabNotes(api, _env("CI_MERGE_REQUEST_PROJECT_ID") or project, int(iid), token) if token and iid
             else LogOnly("the variable PRIVACY_AUTOMATED_GITLAB_TOKEN is not set"))
    server = _env("CI_SERVER_URL") or "https://gitlab.com"
    src, dst = _env("CI_MERGE_REQUEST_SOURCE_PROJECT_ID"), _env("CI_MERGE_REQUEST_PROJECT_ID")
    return Pipeline("gitlab", repository_name(*project.split("/")), int(iid or 0), _env("CI_PROJECT_DIR") or ".",
                    _env("CI_PROJECT_VISIBILITY") == "public", notes, f"{server}/{project}/-/blob/{{sha}}/{{path}}",
                    target=_env("CI_MERGE_REQUEST_TARGET_BRANCH_NAME") or None,
                    fork=bool(src and dst and src != dst), first_look=_asked_first_look(),
                    installed=(_env("CI_PIPELINE_SOURCE") == "push" and bool(_env("CI_COMMIT_BRANCH"))
                               and _env("CI_COMMIT_BRANCH") == _env("CI_DEFAULT_BRANCH")))


def bitbucket_pipeline() -> Pipeline:
    repo = _env("BITBUCKET_REPO_FULL_NAME")
    pr = _env("BITBUCKET_PR_ID")
    token = _env("PRIVACY_AUTOMATED_BITBUCKET_TOKEN")
    notes = (BitbucketNotes(repo, int(pr), token) if token and pr
             else LogOnly("the variable PRIVACY_AUTOMATED_BITBUCKET_TOKEN is not set"))
    return Pipeline("bitbucket", repository_name(*repo.split("/")), int(pr or 0),
                    _env("BITBUCKET_CLONE_DIR") or ".", _env("BITBUCKET_REPO_IS_PRIVATE") == "false", notes,
                    f"https://bitbucket.org/{repo}/src/{{sha}}/{{path}}",
                    target=_env("BITBUCKET_PR_DESTINATION_BRANCH") or None, first_look=_asked_first_look(),
                    # Bitbucket names no default branch: the template runs this on main and master only
                    installed=not pr and bool(_env("BITBUCKET_BRANCH")))


def azure_pipeline() -> Pipeline:
    collection = _env("SYSTEM_COLLECTIONURI")   # https://dev.azure.com/{organisation}/
    m = re.match(r"^https://(?:dev\.azure\.com/([^/]+)|([^./]+)\.visualstudio\.com)", collection)
    org = (m.group(1) or m.group(2)) if m else ""
    project, repo = _env("SYSTEM_TEAMPROJECT"), _env("BUILD_REPOSITORY_NAME")
    pr = _env("SYSTEM_PULLREQUEST_PULLREQUESTID")
    token = _env("SYSTEM_ACCESSTOKEN")
    notes = (AzureNotes(collection, project, _env("BUILD_REPOSITORY_ID"), int(pr), token) if token and pr
             else LogOnly("SYSTEM_ACCESSTOKEN is not given to this step (env: SYSTEM_ACCESSTOKEN: "
                          "$(System.AccessToken))"))
    return Pipeline("azure_devops", repository_name(org, project, repo), int(pr or 0),
                    _env("BUILD_SOURCESDIRECTORY") or ".", False, notes,
                    f"{collection.rstrip('/')}/{urllib.parse.quote(project)}/_git/{urllib.parse.quote(repo)}"
                    "?path=/{path}&version=GC{sha}",
                    merged_ref=f"+refs/pull/{pr}/merge:refs/remotes/pull/{pr}/merge" if pr else None,
                    auth_header=f"AUTHORIZATION: bearer {token}" if token else None,
                    fork=_env("SYSTEM_PULLREQUEST_ISFORK").lower() == "true", first_look=_asked_first_look(),
                    # Azure names no default branch: the template's trigger runs this on main and master only
                    installed=not pr and _env("BUILD_REASON") in ("IndividualCI", "BatchedCI"))


def run_pipeline(p: Pipeline, key: str, url: str) -> int:
    words = HOST_WORDS[p.host]
    if not p.change:
        if p.first_look or p.installed:
            if not key and p.first_look:
                summary("Privacy Automated Preflight: the first look needs the variable PRIVACY_AUTOMATED_KEY. "
                        "Nothing was sent.")
                return 1
            sha = git("rev-parse", "HEAD", cwd=p.root).strip()

            def start() -> int:
                return run_first_look(p.repo, sha, key, "", url, "", {"repository": {"private": not p.public}},
                                      root=p.root, host=p.host, link_to=p.link(sha))
            return start() if p.first_look else run_on_install(p.repo, sha, key, url, p.host, start)
        summary("Privacy Automated Preflight runs on proposed changes (merge or pull requests), and as a first look "
                "when started with PRIVACY_AUTOMATED_FIRST_LOOK=1. Nothing was checked.")
        return 0

    def fail(reason: str) -> int:
        note = (f"**Privacy Automated could not check this change:** {reason}. Nothing is blocked. "
                f"Run this check again to try again.\n\n_{CANNOT_SEE}_")
        summary(note)
        try:
            p.notes.write(note)
        except Exception as e:  # noqa: BLE001 - the job log still says why
            print(f"Could not write the note on the change: {e}")
        return 0

    if p.fork:
        # Not "the host gives a fork no secrets": the live fork test on 14 Dec 2026 saw GitLab (a fork opened by a
        # member runs in the parent project) and Azure Repos hand a fork's run this project's variables.
        summary("Privacy Automated Preflight: not checked. This change comes from a fork, so nothing was sent. "
                "Nothing is blocked.")
        return 0
    if not key:
        return fail("the variable PRIVACY_AUTOMATED_KEY is not set for this pipeline")
    if not p.target and not p.merged_ref:
        return fail(f"{words} did not say which branch the change goes into")
    try:
        source = Checkout(p.root, target=p.target, merged_ref=p.merged_ref, auth_header=p.auth_header)
        found = read_change(source.diff(), source.show, source.list_dir)
    except (subprocess.CalledProcessError, ValueError, OSError) as e:
        print(f"Reading the change failed: {e}")
        return fail("the change could not be read")
    print(f"How it read the change: {source.how}.")
    rules = parse_codeowners(next((t for path in CODEOWNERS_PATHS if (t := source.show("head", path)) is not None),
                                  None))
    dropped = drop_values(found)
    if dropped:
        return fail("this change holds " + "; ".join(sorted(set(dropped))) + ", where a name should be. "
                    "Nothing was sent")
    body = request_body(found, repository=p.repo, change=p.change, commit=source.head, base=source.base,
                        rules=rules, public=p.public)
    body["host"] = p.host
    if found.stops:
        body["drill"] = "ready" if drill_wanted() else "none"
    print(f"What leaves {words} (the whole request, apart from the key):")
    print(json.dumps(body, indent=2))
    try:
        answer = with_drills(url, key, body, found, send(url, key, body),
                             os.path.join(os.environ.get("TMPDIR", "/tmp"), "privacy-automated-drill"))
    except NoAnswer as e:
        return fail(str(e))
    note = fill_where(answer.get("note") or "", found, p.link(source.head))
    try:
        p.notes.write(note or None)
    except Exception as e:  # noqa: BLE001
        summary(f"Privacy Automated answered, but the note could not be written on the change: {e}")
    summary(note or "Privacy Automated Preflight: checked, nothing found.")
    if answer.get("hold"):
        summary(answer.get("hold_line") or HELD)
        return 1
    return 0


def main() -> int:
    """Run on whichever host this is."""
    key = _env("PRIVACY_AUTOMATED_KEY")
    url = _env("PRIVACY_AUTOMATED_URL") or DEFAULT_URL
    if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("GITHUB_EVENT_PATH"):
        return main_github()
    if os.environ.get("GITLAB_CI") == "true":
        return run_pipeline(gitlab_pipeline(), key, url)
    if os.environ.get("BITBUCKET_BUILD_NUMBER"):
        return run_pipeline(bitbucket_pipeline(), key, url)
    if (os.environ.get("TF_BUILD") or "").lower() == "true":
        return run_pipeline(azure_pipeline(), key, url)
    summary("Privacy Automated Preflight could not tell which code host this runs on (GitHub, GitLab, Bitbucket or "
            "Azure DevOps). Nothing was sent.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
