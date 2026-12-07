# STAR-HERD — AGRARIAN Node 2

STAR-HERD is an original research-prototype implementation
developed within the AGRARIAN cascade funding framework.

This package contains the application source extracted from
the functionally validated Node 2 AGRARIAN container image.

## Release identification

Version: 0.2.0-node2-agrarian-manual.3

Target architecture: Linux/AMD64.

## Application functionality

Node 2 provides structured observation ingestion,
persistent CDS integration, semantic matching,
question-specific retrieval and compact semantic responses.

The implementation supports constrained communication
environments and persistent client-side delivery mechanisms
provided by the separate STAR-HERD client components.

## Integrated local validation

The accepted image was validated in a cross-machine
environment using a Linux workstation and a Mac.

Validation included five actual Model 3 observation payloads,
25 controlled semantic queries, persistent database
reconciliation and automatic interruption recovery.

The validation used an isolated synthetic PostgreSQL CDS
and protected SSH forwarding.

Actual AGRARIAN Testbed connectivity and satellite operation
have not yet been established for this release.

## Package scope

The package includes the Node 2 application source,
schemas, dependency requirements, model references
and original packaged licence notices.

Node 1, Node 3, proprietary model adaptations,
development history and operational credentials
are not included.

This source snapshot is not a standalone reproducible
Docker build package.

## Licensing

See LICENSING.md and the original notices in licenses/.

Applicable third-party licensing conditions remain in force.

This document does not grant additional permissions or
revoke previously validly granted permissions.



## Publication and container distribution

This repository contains the validated Node 2 AGRARIAN
application source snapshot and supporting documentation.

The earlier automated container build workflow has been
retired from this release snapshot.

The intended deployment artifact is the separately
validated Linux/AMD64 container image, version
0.2.0-node2-agrarian-manual.3.

Availability of this source snapshot does not establish
availability of the corresponding container image.

See DEPLOYMENT.md for runtime provisioning guidance
and third-party/ for applicable notices and source
references.

