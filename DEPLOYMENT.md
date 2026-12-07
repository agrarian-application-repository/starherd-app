# Node 2 AGRARIAN Deployment

## Deployment profile

Accepted image version:
0.2.0-node2-agrarian-manual.3

Architecture: Linux/AMD64.

Application communication: framed TCP, container port 8000.

Authentication profile: VPN peer identity with explicitly
authorized service principals and mission/session scopes.

Persistent observation storage: external PostgreSQL CDS.

Startup mode: manual protected runtime provisioning.

## Operational configuration

The deployment operator must provide the applicable CDS
connection information and authorized VPN peer configuration.

Operational credentials must not be embedded in the Docker
image, source repository, published configuration or build logs.

The accepted image supports manual runtime configuration
using protected storage under:

    /dev/shm/star-herd-runtime/

Once a container has been deployed with the appropriate
runtime profile, an authorized terminal can invoke:

    python -B -m agrarian_app.cds_runtime provision

The runtime health command is:

    python -B -m agrarian_app.cds_runtime health

Runtime configuration must be supplied securely again when
required following container replacement or restart.

## Deployment limitations

The actual AGRARIAN orchestrator, terminal access,
VPN peer identity and operational CDS connectivity
remain to be validated.

This guidance does not establish operational deployment
compatibility or authorization to distribute the image.

