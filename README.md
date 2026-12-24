# Software Factory

One request in, a finished game, app, website or tool out. A team of Claude Code sessions plans it, builds it, uses it
like a customer, and fixes what is wrong. It never waits for you, but you can watch it live and change its course at any time.

**Status: first version, still being tested.** The first full build from one request has not finished yet.

```sh
./factory.sh build "a typing game where storm clouds carry words"
```

## What you need

- A Mac or Linux computer
- [Claude Code](https://code.claude.com/docs), signed in with your Claude plan
- Python 3.11 or newer, Node 22.18 or newer, and git
- For apps with sign-in or stored data: PostgreSQL 16 (`brew install postgresql@16`)

It runs on your Claude plan only: no API keys and no paid extras. The first run installs a browser and a sandbox into
`~/.software-factory`.

## Commands

| Command | What it does |
|---|---|
| `./factory.sh build "..."` | Makes something. `--out` picks the folder |
| `./factory.sh dashboard` | Opens the live dashboard (`build` opens it by itself) |
| `./factory.sh status` | Shows projects and AI use |
| `./factory.sh open` | Starts the last product and opens it |
| `./factory.sh resume` | Goes on with a paused project |
| `./factory.sh limits --week 60` | Sets how much of your weekly plan it may use |
| `./factory.sh taste ~/projects/one` | Teaches it your taste from a project you like (`--disliked` for one you don't) |
| `./factory.sh feedback "too dark"` | Tells it what you think, for every project after |
| `./factory.sh undo` | Takes back the last upgrade |

## How it works

1. **Plan.** The lead decides everything. Someone else writes user checks that the builders never see.
2. **Design.** Three quick mockups are drawn. You can pick one on the dashboard, or a critic does. Only that one is built.
3. **Build.** One Claude builds small and medium projects in one go. For big ones the lead makes a shared base, then up to 6
   builders work side by side, each owning separate files. A big game first gets a tiny playable test, because a picture cannot
   show whether it is fun. Games, websites and apps start from a base that is already set up and tested.
4. **Critique.** A fresh Claude uses the whole product in a real browser and never sees the code. It tries every promise and scores
   how it works, looks, how easy it is and how much joy it gives. No score may be low. Whoever built it fixes what was found. At most 3 rounds.
5. **Finish.** One full check: every test, the hidden user checks and an attempt to break in.

The picture version is in [docs/architecture.html](docs/architecture.html).

## Watch it and steer it

The dashboard opens when a build starts, at `http://localhost:4747`. It shows who is working on what, the designs, the latest
pictures, what changed, the problems found and fixed, anything that needs a look, and AI use. You can also:

- **Talk to the team.** Your message goes straight to everyone who is making something, and into every later step. You get an
  answer there. If something already built has to change, it goes to the front of the fix list.
- **Try the version so far**, in a copy that does not disturb the work.
- **Pick a design, pause and continue.**
- **Ask for changes after it is finished.** The team starts again on just that.

If you say nothing, it decides by itself. The dashboard works only on your computer, and only its own page can give orders.

**It improves itself from your projects.** Nothing is built just for testing.

1. After a project it looks at where time and AI went, and picks at most one idea. Taking a step away comes first.
2. If it can, it redoes only the step that changes, a few times, from a saved project.
3. It tries the idea on your next 3 projects and compares them with earlier ones. It keeps it, or switches back if they score
   lower, need more repairs, or use clearly more AI. If something breaks, it switches back at once.

It tells you each time, and `./factory.sh undo` takes the last change back. Three projects are still weak proof, so undo matters.
It cannot change its own tests, limits or safety rules. A lesson is used only once 3 projects support it.

## Nothing runs forever

- A command that does nothing for 3 minutes is stopped, and the Claude that ran it is told to try another way.
- A Claude that goes silent for 6 minutes is restarted from where it was.
- When a Claude has answered, the factory moves on within seconds. It never waits for what was left running.
- Every program carries a hidden mark, so servers and helpers are stopped with the Claude that started them, even detached ones.
- A Claude that keeps meeting the same error is told to change its approach. If that fails too, the work is stopped and listed
  as missing, so it does not use up your plan.
- If the control room itself freezes or crashes, it is restarted from the last save, and it says why.
- After a pause or a crash, each Claude goes on in the conversation it was having.

What was stopped or restarted shows on the dashboard under "Needs a look".

## Limits and safety

- Sessions and the products they make run in a sandbox. They can write only in the project's folder and reach only package
  registries. They cannot read the rest of your home folder, and your keys and tokens are not passed on.
- Programs in the sandbox can reach other services on your own computer, such as a local database without a password.
- The standard limits are 60% of your weekly plan, with 5% of that for upgrades, and half of the rest for one project.
  There is no time limit. At a limit it waits for your plan to reset, or stops if you prefer.
- Use is read from Claude Code's own figures. If you use Claude while it works, that counts as the factory's too.

## Good to know

- `REPORT.md` in every result lists what is missing. Read it.
- Putting an app online needs your own server. `./launch.sh` in the app does it with Docker, and `./launch.sh undo` goes back.
- Have an expert check anything that handles money, health or legal matters.

## Tests

```sh
python3 -m unittest discover -s tests
```

This includes a rehearsal: whole builds from request to report, with a stand-in for Claude but real installs, checks and servers.
Add `REHEARSE_APP=1` to include an app with its database.

MIT licensed. Parts from others are listed in [THIRD_PARTY.md](THIRD_PARTY.md).
