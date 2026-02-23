
# darkmesh-skill-warm-intro

Warm-intro skill plugin for `darkmesh-sdl`.

This repo contains:
- PSI-based candidate matching
- Consent-gated reveal flow
- Listener loop that pulls relay posts and responds to requesters

## Install (dev)

```bash
pip install -e ../darkmesh-sdl
pip install -e .
```

## Listener

```bash
python -m darkmesh_skill_warm_intro.listener --config ../darkmesh-sdl/config/node_a.json
```
