# reel

`reel` orchestrates AI video production for a channel: a channel declares what to make,
`reel` runs the steps, checks what they produce and stops at gates for the owner to
review. The core knows nothing about what a video is about.

## The tool and the channel

**Kit**:
The installed `reel` tool: the harness together with the packs that ship with it.
_Avoid_: install, distribution

**Harness**:
The part of the kit that runs pipelines, checks artifacts, tracks staleness and holds
gates; it has no knowledge of any video format.
_Avoid_: core engine, framework, runtime

**Pack**:
A self-contained recipe for one kind of video: its pipelines, the prompts for each
stage, its checks and its helper tools. Packs ship with the kit and are copied into a
channel.
_Avoid_: format pack, template, plugin, skill

**Channel**:
One video channel, kept in its own folder and git repository, holding its identity,
its harness settings and its own copies of the packs it uses.
_Avoid_: project, workspace

**Channel identity**:
The description of a channel (subject, tone, topics it refuses) that every agent stage
is given.
_Avoid_: profile, persona, branding

## Making a video

**Video**:
One production run through one pipeline in a channel, from brief to final output.
_Avoid_: job, episode, project

**Short**:
A video of up to about ninety seconds.
_Avoid_: reel, clip

**Long**:
A video of several minutes or more, assembled from scenes.
_Avoid_: full video, long-form episode

**Pipeline**:
The declared graph of stages and artifacts that turns a brief into a final output. A
pipeline belongs to a pack and is named with the pack as prefix.
_Avoid_: workflow, flow, recipe

**Stage**:
One step of a pipeline: it needs some artifacts and makes others.
_Avoid_: step, task, node

**Executor**:
The way a stage does its work: `agent` (an AI coding agent works from prompts) or
`command` (a program runs).
_Avoid_: runner, worker

**Agent adapter**:
The piece that lets the harness drive one AI command-line agent (Claude Code, Codex,
Antigravity) through one common interface.
_Avoid_: provider, driver, backend

**Scene**:
One self-contained segment of a video, made on its own and later assembled with the
others. Shorts and Longs are both made of scenes.
_Avoid_: shot, segment, part

**Brief**:
The input that starts a video: what it should be about.
_Avoid_: prompt, request, idea

**Final**:
The finished video file a pipeline produces.
_Avoid_: output, render, export

## Keeping it right

**Artifact**:
A named file or folder a stage makes, identified by the hash of its content.
_Avoid_: output, asset, product

**Fingerprint**:
Everything a stage ran on, taken when it ran: its input artifacts, its own definition
(the files and settings it uses) and the agent chosen for it. A stage whose fingerprint
now differs from the recorded one is stale.
_Avoid_: checksum, signature, version

**Stale**:
The state of an artifact, and of the stage that made it, whose fingerprint changed
since it was made, so it must be made again; so is everything made from it.
_Avoid_: outdated, dirty, invalid

**Promote**:
Moving a stage's output from its staging area to its official place, which happens
only after every blocking check passes.
_Avoid_: publish, commit, accept

**Check**:
A rule an artifact must pass, verified by code; a blocking check failing stops the
artifact from being promoted.
_Avoid_: test, validation, DoD

**Gate**:
A point where the pipeline stops until the owner approves or rejects what was made.
_Avoid_: checkpoint, review step, approval
