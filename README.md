# VideoToSlides

Turns lecture recordings and YouTube videos into slide decks: finds the slides
in a video, lets you review and crop them, and exports PowerPoint, PDF or
Google Slides. Based on https://github.com/kagiorgos/slides-extractor

## Run it

```bash
scripts/run.sh     # sets up .venv, (re)starts the server, prints its URL
scripts/login.sh   # a login link for the owner
```

Needs Python 3.11+ and ffmpeg; YouTube downloads also need deno or node.
`scripts/run.sh manage ...` is the admin CLI, and `docker/run.sh` builds and runs
the hardened container.

## Where things are

| | |
|---|---|
| `config/config.yaml` | server and Docker settings (gitignored; `config.example.yaml` is the committed copy) |
| `config/secret.key` | decrypts the database -- back it up with the app directory |
| `config/language.yaml` | every string in the UI |
| `~/.config/videotoslides/` | `control.db` (the owner, the instances, Video settings), and `instances/<id>/`: each instance's own database, slide images, uploads and log |

One server hosts one or more instances: separate sets of accounts and videos
that cannot see each other. The owner makes and opens them on the Instances
screen. Each instance's jobs run in the background from its own database and
files; the worker limits are the whole server's.

There are two settings screens, both the owner's, both for the whole server.
**Video settings** holds processing, the Google client and slide detection,
in `control.db`. **Server** is `config.yaml` itself. A value set on Video
settings wins, and Server marks each key it overrides.

## For scripts and agents

Every account can make API keys, sent as `Authorization: Bearer <key>`. The same
keys speak MCP at `/mcp`, where an agent can queue videos, follow them, pick
slides and start exports:

```bash
claude mcp add --transport http videotoslides http://localhost:8010/mcp --header "Authorization: Bearer <key>"
```

## Tests

```bash
.venv/bin/python -m unittest discover -s app/tests -t .
```

`pip install httpx` in the venv to run the route tests too; they skip without it.
