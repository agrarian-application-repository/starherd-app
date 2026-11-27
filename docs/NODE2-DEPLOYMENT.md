# STAR-HERD Node 2 Deployment

## Runtime

- Platform: Linux/AMD64.
- Python: 3.11.
- Application entry point: src/app.py.
- Transport: authenticated, length-prefixed TCP.
- Container port: 8000.
- Runtime user: non-root, UID/GID 10001.
- Authoritative storage: external PostgreSQL-based CDS.
- Embedding model: bundled, pinned MiniLM model.

## Container preparation

The root Dockerfile is used through the build utility:

    src/node2/deployment/build_candidate.py

The utility prepares an allowlisted build context,
reconstructs the internal Python package layout,
verifies the pinned model files and builds the image.

For local preparation, supply the verified model
directory and a unique candidate version:

    python3 src/node2/deployment/build_candidate.py \
        --version 0.2.0-node2-local.1 \
        --model-directory /path/to/verified/model

A full local build requires Docker and an initialized,
committed source repository.

The generated build artifacts remain outside Git tracking.

A direct docker build from the repository root is not
the supported build procedure.

## Automated publication

GitHub Actions provisions and verifies the pinned model,
builds the container and checks packaged dependencies
and offline embedding functionality.

Successful publication targets:

    ghcr.io/agrarian-application-repository/starherd-app

The workflow publishes the latest tag and a source
commit-specific tag.

## Runtime configuration

The supplied configuration templates are:

- configuration/node2.env.example
- configuration/services.example.json

Actual environment variables and service authorization
files must be supplied privately by the deployment operator.

The runtime does not automatically load dotenv files.

Service authorization uses distinct context and query
identities with explicit operational scopes.

The protected service configuration is supplied at:

    /run/secrets/star-herd-services.json

Mount protected configuration and applicable certificates
read-only with permissions suitable for UID/GID 10001.

CDS credentials, service tokens, VPN configurations
and private certificates must not be embedded in the
image or committed to Git.

CDS transport security must follow the agreed
operator configuration without automatic downgrade.

## Startup sequence

1. Supply the approved runtime environment and secrets.
2. Execute the migrate command to initialize the
   application schema.
3. Execute the check command to verify schema readiness.
4. Execute the serve command to start the TCP service.
5. Verify application health and external connectivity.

The container defaults to the serve command.
The runtime also supports migrate, check and health.

The operator must authorize schema initialization
and provide the required CDS access permissions.

## Application connectivity

Node 1 and Node 3 communicate with Node 2 through
their respective approved protected network routes.

Node 2 connects independently to external CDS.

The TCP service is not an HTTP endpoint.

## Deployment acceptance

Successful image construction and offline packaging
checks do not establish Testbed runtime readiness.

Actual deployment requires verification of runtime
configuration, CDS access, TCP connectivity and
end-to-end application communication.
