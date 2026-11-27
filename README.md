# STAR-HERD

## Application overview

STAR-HERD is a distributed livestock monitoring
application developed within the AGRARIAN project.

The application processes drone imagery close to
where it is captured and transmits compact,
machine-readable observations rather than streaming
raw imagery to a cloud service.

Farmers can query recent livestock observations
through a responsive browser-based application
and receive concise, evidence-linked answers.

## Node Type

STAR-HERD follows a distributed edge-satellite-cloud architecture.

- Node 1: UAV/edge-based offline GPU inference and context delivery.
- Node 2: AGRARIAN satellite Testbed semantic backend,
  running on Linux/AMD64 without requiring a GPU.
- Node 3: Farmer-facing application hosted separately.

The primary AGRARIAN container image corresponds to Node 2.

## Application Objective

Enable bandwidth-efficient, evidence-linked livestock monitoring
through on-board image analysis, compact semantic context
transmission and lightweight semantic retrieval.

## Use Case Description

The livestock monitoring use case supports farmers in reviewing
recent UAV observations without requiring continuous transmission
of raw imagery.

Durable buffering and retransmission support operation across
temporary communication interruptions.

## Distributed architecture

The application comprises three interconnected nodes.

### Node 1 - Edge inference and context delivery

- On-board livestock image processing.
- GPU-accelerated multimodal inference.
- Livestock presence, estimated count and spatial
  grouping information.
- Compact machine-readable context generation.
- Persistent local buffering and automatic retry
  during temporary communication interruptions.
- Verified delivery acknowledgement.

### Node 2 - Semantic backend

- Authenticated TCP context ingestion.
- Conversion of compact observations into the
  supported CDS representation.
- External PostgreSQL-based CDS storage.
- Semantic retrieval and evidence-grounded
  answer generation.
- Offline operation of the bundled semantic
  embedding model.
- No authoritative observation storage within
  the backend container.

### Node 3 - Farmer application

- Responsive desktop and mobile browser interface.
- Mission and observation selection.
- Observation history and period filtering.
- Location, timestamp and livestock information.
- Five predefined semantic query categories.
- Persistent query buffering and automatic retry.
- Authenticated communication with the backend.

## Farmer queries

The application supports five question categories:

1. Isolation
2. Lameness
3. Latest observation
4. Mission summary
5. Observations needing review

Answers reflect the available observation evidence.
They do not establish clinical diagnoses or confirm
animal health.

## Communication

Node 1 and Node 3 communicate with Node 2 through
authenticated TCP sockets over approved protected
network routes.

Persistent buffering on the edge nodes supports
information delivery during temporary connectivity
interruptions.

Node 2 retrieves and stores authoritative application
data through the external CDS.

## Publication scope

STAR-HERD comprises three interconnected nodes.
This repository currently provides the implementation
required for deployment of Node 2 within the AGRARIAN
Testbed environment.

Node 1 and Node 3 directories are reserved placeholders.
Their implementations and deployment assets are maintained
separately.

## Deployment components

| Component | Location | Publication status |
| --- | --- | --- |
| Application entry point | src/app.py | Included |
| Node 1 runtime and delivery | src/node1/ | Reserved |
| Node 2 semantic backend | src/node2/ | Included |
| Node 2 deployment utilities | src/node2/deployment/ | Included |
| Node 3 application | src/node3/ | Reserved |
| Required shared modules | src/shared/ | Included |
| Dockerfile | Dockerfile | Included |
| Dependencies | requirements.txt | Included |
| Configuration templates | configuration/ | Included |
| Information exchange schemas | docs/schemas/ | Included |

## Use instructions

The published application targets Linux/AMD64
and runs as a non-root container.

Node 2 communicates through authenticated TCP
on port 8000 and uses external PostgreSQL-based CDS
for authoritative application storage.

GitHub Actions prepares the pinned embedding model,
builds the Node 2 container, performs offline packaging
checks and publishes the verified image to GHCR.

The root Dockerfile is used through the allowlisted
build utility, which prepares the internal runtime
package and required model assets.

See [Node 2 deployment instructions](docs/NODE2-DEPLOYMENT.md)
for build and runtime requirements.

## Configuration

Node 2 configuration templates are provided in
[configuration/](configuration/).

Actual credentials, service tokens, network endpoints
and operational identifiers must be supplied privately.

Offline template syntax validation:

    python3 -B configuration/check_templates.py

Operational configuration must not be committed
or embedded into container images.

## Model artifacts

Node 1 inference checkpoints are not distributed
through this repository.

The Node 2 semantic embedding model is identified
and integrity-checked through the pinned
[src/node2/deployment/model-lock.json](src/node2/deployment/model-lock.json).

## License

See [LICENSE](LICENSE) and the applicable
[model licensing notices](docs/licenses/).
