"""Pure parsers for the Silver projection (Kata fqr3): structured Collector records and process statements.

Nothing here touches a database or a file. Every function takes text already read from a qualified,
selected document and returns plain values, so the rules are testable on their own and never model-driven:

* ``structured`` reads one retained JSON record (a Jira ``normalized-ticket``, a ServiceNow ``incident`` /
  ``problem`` / ``change_request`` record, a CMDB ``cmdb_ci`` item or ``cmdb_rel_ci`` relationship) and
  returns ``(kind, fields)``, or ``None`` for anything else. A field the record lacks stays empty; a value is
  never guessed.
* ``statement`` reads one line of prose. Only an explicit, labelled statement (``Process:``, ``Actor:``,
  ``Governed by:`` and so on) produces a business-process or domain fact; free text produces nothing, so
  every process node and edge is the literal content of a cited line.
"""
import hashlib
import json
import re

WORK_TABLES = ("incident", "problem", "change_request")
PROCESS_LABELS = {"process": "process", "workflow": "workflow", "capability": "capability"}
ENTITY_LABELS = {"actor": "actor", "role": "role", "feed": "external_feed", "external feed": "external_feed",
                 "system": "system"}
RULE_LABELS = ("rule", "governed by")
LINKS = ("depends on", "uses ci")
LABELS = (*PROCESS_LABELS, *ENTITY_LABELS, *RULE_LABELS, *LINKS)
NAME_LIMIT = 200
_STATEMENT = re.compile(
    r"^\s*(?:>\s*)*(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+)?(?:\*\*|__)?(" + "|".join(
        re.escape(label) for label in sorted(LABELS, key=len, reverse=True))
    + r")(?:\*\*|__)?\s*:\s*(?:\*\*|__)?\s*(\S.*?)\s*$", re.I)


def identifier(prefix, *parts):
    """A stable node ID: the prefix and the first 16 hex digits of the hash of the parts."""
    return prefix + "-" + hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]


def normal(value):
    """The comparison form of a name: whitespace collapsed, case folded."""
    return " ".join(str(value).split()).casefold()


def text_of(value):
    """A record value as text; a reference object ``{"value": ..., "display_value": ...}`` reads as its value."""
    if isinstance(value, dict):
        value = value.get("value", value.get("display_value"))
    if value is None or isinstance(value, (dict, list)):
        return ""
    return str(value).strip()


def structured(text):
    """``(kind, fields)`` for a retained structured record's text, else ``None``.

    Kinds: ``work_item`` (``system``, ``type``, ``ref``, ``title``, ``status``, ``updated``, ``body``, ``ci_refs``, ``instance``),
    ``cmdb_item`` (``sys_id``, ``name``, ``sys_class_name``, ``operational_status``) and
    ``cmdb_relationship`` (``sys_id``, ``type``, ``parent``, ``child``).
    """
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("fields"), dict) and isinstance(value.get("table"), str) and value.get("sys_id"):
        fields, table = value["fields"], value["table"]
        sys_id = text_of(value["sys_id"])
        instance = text_of(value.get("instance"))
        if table in WORK_TABLES:
            return "work_item", {
                "system": "servicenow", "type": table, "ref": text_of(value.get("number")) or sys_id,
                "title": text_of(fields.get("short_description")), "status": text_of(fields.get("state")),
                "updated": text_of(fields.get("sys_updated_on")) or text_of(value.get("upstream_version")),
                "body": text_of(fields.get("description")),
                "ci_refs": list(dict.fromkeys(
                    [r for r in [text_of(fields.get("cmdb_ci"))] if r] + ci_references(text_of(fields.get("description"))))),
                "instance": instance, "anchor": '"sys_id"'}
        if table == "cmdb_rel_ci":
            return "cmdb_relationship", {
                "sys_id": sys_id, "type": text_of(fields.get("type")), "parent": text_of(fields.get("parent")),
                "child": text_of(fields.get("child")), "instance": instance, "anchor": '"sys_id"'}
        if table.startswith("cmdb_ci"):
            return "cmdb_item", {
                "sys_id": sys_id, "name": text_of(fields.get("name")),
                "sys_class_name": text_of(fields.get("sys_class_name")) or table,
                "operational_status": text_of(fields.get("operational_status")), "instance": instance, "anchor": '"sys_id"'}
        return None
    if all(isinstance(value.get(key), str) and value[key].strip() for key in ("key", "summary", "status")):
        # The Collector's ``normalized-ticket`` holds ``description_text`` and ``comments[*].body_text``;
        # ``description`` is read as a fallback for an older or hand-made record.
        comments = [text_of(c.get("body_text", c.get("body"))) for c in value.get("comments") or ()
                    if isinstance(c, dict)]
        body = "\n".join([text_of(value.get("description_text") or value.get("description")), *comments])
        return "work_item", {
            "system": "jira", "type": "jira_issue", "ref": value["key"].strip(), "title": value["summary"].strip(),
            "status": value["status"].strip(), "updated": text_of(value.get("updated")), "body": body,
            "ci_refs": ci_references(body), "instance": "", "anchor": '"key"'}
    return None


_CI_LINE = re.compile(r"^\s*(?:>\s*)*(?:[-*+]\s+)?(?:\*\*|__)?(?:affects ci|configuration items?|ci)(?:\*\*|__)?\s*:\s*(\S.*?)\s*$", re.I)


def ci_references(text):
    """The configuration items a ticket or record body names on explicit ``Affects CI:`` / ``CI:`` /
    ``Configuration item:`` lines (outside fenced code), comma or semicolon separated, in order, without repeats."""
    lines = list(enumerate(text.splitlines(), 1))
    code = fenced_lines(lines)
    found = []
    for number, line in lines:
        match = None if number in code else _CI_LINE.match(line)
        if match:
            found.extend(name.strip(" `*_.") for name in re.split(r"[;,]", match[1]) if name.strip(" `*_."))
    return list(dict.fromkeys(found))


def statement(line):
    """``(label, value)`` for a labelled process or domain statement line, else ``None``.

    The label is lower case; the value has surrounding emphasis and a trailing period removed. A value
    longer than ``NAME_LIMIT`` characters is not a name and produces nothing.
    """
    found = _STATEMENT.match(line.rstrip("\r\n"))
    if found is None:
        return None
    value = re.sub(r"^(?:\*\*|__)+|(?:\*\*|__)+$", "", found[2]).strip().rstrip(".").strip()
    if not value or len(value) > NAME_LIMIT:
        return None
    return found[1].casefold(), value


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def fenced_lines(lines):
    """The line numbers of ``[(number, text)]`` inside, or delimiting, a fenced code block.

    A fence opens on three or more backticks or tildes and closes only on the same character at least as long
    with nothing after it (CommonMark), as ``renditions.heading_sections`` reads it; an unclosed fence runs to the end."""
    inside, fence = set(), None
    for number, text in lines:
        match = _FENCE.match(text.rstrip("\r\n"))
        if fence is not None:
            inside.add(number)
            if match and match[1][0] == fence[0] and len(match[1]) >= fence[1] and not match[2].strip():
                fence = None
        elif match and not (match[1][0] == "`" and "`" in match[2]):
            fence = (match[1][0], len(match[1]))
            inside.add(number)
    return inside


def relation_edge(relation_type):
    """``"depends_on"`` and which way for a CMDB relationship type, or ``None`` when it is not a dependency.

    ``Depends on::Used by`` reads parent depends on child; ``Used by::Depends on`` reads child depends on
    parent. Other types stay relationships without an ontology edge.
    """
    head = normal(relation_type.partition("::")[0])
    if head == "depends on":
        return "parent-to-child"
    if head == "used by":
        return "child-to-parent"
    return None
