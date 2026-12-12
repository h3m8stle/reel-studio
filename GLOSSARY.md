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
is given, read from the video's pinned G1 positioning revision.
_Avoid_: profile, persona, branding

**Positioning**:
The channel's approved editorial definition—audience, niche, angle, viewer promise,
language, tone, formats, priority platform, editorial boundaries, and operational
limits—used to select a pack and supply each video's channel identity.
_Avoid_: strategy, channel brief, brand guide

**Positioning revision**:
A specific version of the channel's **Positioning**. An approved revision supplies
the **Channel identity** for videos that start under it.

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

**Media artifact**:
An **Artifact** containing audio, images, or video that the channel can regenerate
from its retained production inputs.

**Item**:
One entry of an ordered list artifact: a unique `id` and the `data` a pack gives it. A
scene is an item in the packs that use scenes.

**Foreach stage**:
A **Stage** that runs once per **Item** of a list artifact another stage made. Its
attempts, fingerprint, checks and promotion are kept per item, so a failed or changed
item runs alone.

**Artifact collection**:
An ordered group of artifacts produced by applying one **Stage** to a list of
items. Each member belongs to one item in the list.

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

**Cross-review**:
A review of an artifact by a **Reviewer** other than the stage that made it, which must
leave no blocking **Defect** open before the owner reaches the gate for that artifact.
_Avoid_: AI review, second opinion, QA pass

**Reviewer**:
The stage that makes a **Cross-review**, run by an agent or model different from the
stage that made the artifact.
_Avoid_: judge, grader, checker

**Defect**:
A flaw a **Reviewer** finds in an artifact, with a code, a severity (blocker, major or
minor), a location and an excerpt. Blocker and major defects are blocking.
_Avoid_: finding, issue, error

**Review round**:
One run of the stage that made the artifact, caused by the open defects of a
**Cross-review**.
_Avoid_: retry, iteration, attempt

**Accepted defect**:
A defect the owner chose to approve the artifact with, recorded with a reason.
_Avoid_: waiver, override, ignored defect

**Gate**:
A point where work stops until the owner approves or rejects what was made before
continuing—covering channel-level positioning approval (G1) as well as stops inside a
pipeline (such as G2 and G3).
_Avoid_: checkpoint, review step, approval

**G1**:
The channel positioning gate where the owner reviews and approves a channel positioning
revision before production starts; each video pins the approved G1 revision recorded when
it begins.
_Avoid_: positioning review, channel gate

**G2**:
The script gate where the owner reviews and approves a video's script in context before
assembly or rendering begins.
_Avoid_: script review, copy gate

**G3**:
The final gate where the owner reviews and approves the finished video—voiceover, visuals,
subtitles, and meaning—before handoff.
_Avoid_: final review, QA gate, publish gate

**Handoff**:
Releasing an approved output across a boundary—passing an approved G1 positioning revision
into pack selection and production, or releasing a G3-approved final for publishing;
videos not yet handed off remain subject to pending G1 boundary reviews.
_Avoid_: delivery, release, publish

**Boundary review**:
The channel owner's review of videos that had not reached **Handoff** when a
stricter mandatory editorial boundary took effect. The owner clears unaffected
videos or holds affected videos until they return to the gate that needs another
approval.
