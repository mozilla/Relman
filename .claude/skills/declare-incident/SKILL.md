---
name: declare-incident
description: Declare a Mozilla incident — ask for the incident name, create the Slack channel #incident-YYYY-MM-DD-incident-name, copy the Mozilla incident report template into a new Google Doc and fill in the starting fields, then draft the declaration message for #incidents. Use when asked things like "declare an incident", "start an incident for X", "set up an incident channel and doc". Not for security incidents, which use the Security Incident process.
---

# Declare incident

Follows Phase 2 of [Managing an Incident](https://mozilla-hub.atlassian.net/wiki/spaces/MIR/pages/2790621273/Managing+an+Incident):
severity, Slack channel, incident report, declaration message. You are
helping the Incident Commander (IC); they decide, you do the typing.

**Security incidents:** if the user says it is security-sensitive, stop and
point them to the [Security Incident process](https://mozilla-hub.atlassian.net/wiki/spaces/SECURITY/pages/27165574/Security+Operations).

## The rules

- **Never post to Slack.** The declaration in `#incidents` is drafted for the
  user to paste, never sent. The only Slack write is creating the channel.
- **Confirm before creating anything.** Show the channel name, visibility and
  doc title, and get a go-ahead (AskUserQuestion) before the channel or doc
  exists. Neither is easy to undo.
- All times are UTC, `YYYY-MM-DD hh:mm`, 24-hour. Leave a field blank rather
  than guess it.

## Tools needed

Slack MCP named `slack` (`mcp__slack__slack_create_conversation`,
`mcp__slack__slack_read_user_profile`, `mcp__slack__slack_search_users`),
Google Drive (`mcp__google-drive__copy_file`) and Google Docs
(`mcp__google-docs__*`). If one is missing, say which and stop before asking
anything else.

## 1. Ask

The incident name is the argument if given, otherwise ask for it first. Then
ask for the rest in one AskUserQuestion round (skip what the user already
said):

- **Impact statement**, in the form `<summary of impact> affecting <who>
  <since when>`. Good: `Users on macOS can't upgrade to Firefox 144`. Bad:
  `ServiceX problems`. Push back once on a vague one.
- **Severity**, S1–S4, with a one or two sentence rationale. Link the
  [Severity Levels Guide](https://mozilla-hub.atlassian.net/wiki/spaces/MIR/pages/20512894/Severity+Levels+Guide)
  if they are unsure. When uncertain, go higher; it is cheaper to downgrade.
- **Incident Commander**: default is the user (read their name from
  `slack_read_user_profile` with no arguments).
- **Affected audience** (Firefox users or internal teams) and **effect**.
- **Detection method**: Automated Alert or Manual/Human.
- **Impacted entities** (application codes, e.g. `firefox`), any **Jira /
  Bugzilla** ids, and who to **cc**.
- **Visibility**: public channel and Staff-and-NDA'd doc by default. Private
  channel and a restricted doc only for S1 PR-sensitive incidents; the IC may
  also choose private.

## 2. Names

Date is today's date in UTC. Slug the incident name: lowercase, spaces to
dashes, drop anything but `a-z0-9-`, collapse repeated dashes.

- Channel: `incident-YYYY-MM-DD-<slug>` (Slack wants it without the `#`;
  max 80 characters, trim the slug if needed)
- Doc: `YYYY MM DD Incident report: <Incident name>`

## 3. Confirm, then create

AskUserQuestion with the channel name, visibility, doc title and the field
values from step 1. On approval:

1. **Channel**: `mcp__slack__slack_create_conversation` with the name above,
   private only if chosen. Keep the channel id and link.
2. **Doc**: `mcp__google-drive__copy_file` of template
   `1hdg-n6jsN0g_IL5Dx4NQRHxE22O5iz66JJs4AoR-XbI` with the doc title, into the
   template's own folder `0AA_mokBDch6GUk9PVA` (the shared drive the
   Confluence copy link targets). Do not copy collaborators or comments.
   Keep the new doc id and URL.

## 4. Fill in the doc

Work only on the copy, never the template. `fetch_all_tabs` first, then:

- Heading `Incident: <Title>` → `Incident: <Incident name>`
- **Severity Rationale** → the rationale
- **Jira Ticket/Bug Number** → ids, as links
- **Time Declared** → now, UTC. Leave the other times blank except
  **Time of First Impact** if the user gave it.
- **Impacted Entities**, **Slack Channel** (channel
  link) → the values
- **Who's on Point → Current Incident Commander** → the IC's name
- **Impact** → the impact statement
- **Timeline** → first row: declared time, the IC, `Incident declared`

`replace_text` handles placeholder text; the empty field cells need
`insert_text` at the cell's index from the fetch. Re-fetch afterwards and
check each field landed in the right cell; if a field cannot be filled, list
it in the final report rather than leaving the user to find it.

**Leave the dropdowns alone:** Incident Severity, Current Status and
Detection Method are Google Docs dropdown chips, and none of the Docs tools
can select a value; writing text there leaves a stray string beside the chip
or replaces it. Never touch those three cells. The user picks them in step 6.

Do not delete the template's instruction text or sections; the IC removes
what they don't need.

## 5. Draft the declaration

Do not send. Print this in a code block so it copies cleanly. The user pastes
it into Slack, which does not turn `<#C…>` or `<@U…>` markup into links, so
write readable plain text: the channel as `#incident-YYYY-MM-DD-<slug>`, people
as `@Full Name`. Drop the `cc` line if nobody was given to cc.

```
I am reporting a new incident: <incident title>

* the Incident Commander is <name>
* the incident severity is: <S1–S4>
* the incident doc is: <doc url>
* the incident status will be updated in <incident slack channel>
* the affected audience: <Firefox users or internal teams?>
* the incident effect is: <what is happening to the affected audience>
* cc <people in the reporting chain>
```

## 6. Report

Finish with the channel link, doc link, the declaration block, and the
remaining manual steps from the Confluence page:

- In the doc, pick the three dropdowns: **Incident Severity** = `S<n>`,
  **Current Status** = `In Progress`, **Detection Method** = the chosen value.
  Give the actual values.
- Bookmark the doc in the channel and invite the incident team (partner
  incidents need Bizdev/Legal).
- Post the declaration in `#incidents`.
- Set a status-update reminder: every 30 min for S1, every 3 hours for S2.
- For S1 or S2, Communications should be a separate person.
