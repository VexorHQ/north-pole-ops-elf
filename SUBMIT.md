# Hack-mas submission package — North Pole Ops Elf

Prepared 27 Dec 2026, **not submitted**. Gate: Junes ACC + his X post
link first. Form fields below are the real fields of the official
form (https://fly.io/hackmas/ → "send us a link to your code",
docs.google.com form "Hackmas: submit your agent", checked
27 Dec 2026). Deadline: before midnight PST Friday 1 Jan 2027
= 2 Jan 2027 15.00 WIB. Form says due 11:59 PM Pacific January 1,
winners announced by January 7.

## Form answers (copy-paste ready)

**Your name \***
```
Vexor
```

**Email address \***
```
vexordev@proton.me
```

**The email on your Fly.io account, if it's different from the one above**
```
(leave blank — same address)
```

**What is your agent called? \***
```
North Pole Ops Elf
```

**What does your agent do? A sentence or two is perfect. \***
```
North Pole Ops Elf lives on a Fly.io Sprite and patrols my Fly fleet through a Sprites connector (the Machines API token never enters the Sprite), journaling every state change, pricing every machine, flagging anomalies and idle machines with dollar figures, and publishing a weekly savings report in a gloriously tacky sweater dashboard. A scheduled operator outside the Sprite stops allowlisted idle machines: $5.50/month down to $0.27.
```

**Which Sprites connector (or connectors) did you use? \***
```
Custom connector to the Fly.io Machines API (api.machines.dev), read-only. The elf discovers it from inside the Sprite (sprite-env connectors find api.machines.dev -> match=connected) and patrols apps/machines/volumes through the Sprites gateway; the API token never enters the Sprite. Stops are requested by the elf and executed by a scheduled operator outside the Sprite, allowlist-only.
```

**Link to your code (public github repo) \***
```
https://github.com/VexorHQ/north-pole-ops-elf
```

**Link to your demo (tell your agent to make the url public) \***
```
https://elf--hackmas--default--vexordev.sprites.app
```
Demo video (attached to the X post): `demo-real.mp4` in the repo
working tree; judge pages: `/try`, `/report`, `/whatif`, `/budget`,
`/timeline`, `/history`.

**Link to your post on X, Bluesky, LinkedIn, or Reddit (the one where you tagged @flydotio) \***
```
[PENDING — Junes posts first, then paste the link here]
```

**Is there anything else you'd like the judges to know?**
```
Built during Hack-mas (26 Dec 2026 - 1 Jan 2027) with AI tools, as the rules allow. Everything the dashboard shows is real patrol data from my own Fly org (2 apps, 3 machines, 3 regions, 1 volume, all currently stopped to save credit); estimates are labelled with assumptions and confidence, stale data is labelled STALE, and simulated actions are labelled simulations. The ugly sweater is intentional. Also entering for the Ugliest Sweater Award.
```

## Checklist before hitting submit

- [ ] Junes ACC on the final checkpoint
- [ ] Junes posts on X with demo-real.mp4 attached, tags @flydotio
- [ ] X post link pasted into the form field above
- [ ] Dashboard URL opens without login (re-verify same day)
- [ ] Repo public, README current, no secrets (scan before submit)
- [ ] Submit before 2 Jan 2027 15.00 WIB; screenshot the confirmation
- [ ] One entry; do not submit twice

## X post (Junes posts, attach demo-real.mp4)

```
My Hack-mas agent is alive 🎄 North Pole Ops Elf lives on a @flydotio Sprite, patrols 2 apps across 3 regions through a Sprites connector (token never enters the Sprite), guards a monthly budget with 50/80/100% staged warnings, merges everything into a filterable judge timeline, and now ships a ready-to-send submission package. $5.50/month down to $0.27. Try it: https://elf--hackmas--default--vexordev.sprites.app #Hackmas
```
