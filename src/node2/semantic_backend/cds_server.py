"""Bounded asyncio TCP listener; all database work stays in bounded worker threads."""

from __future__ import annotations

import asyncio

from .cds import CdsError
from .cds_transport import VERSION, TransportError, encode, read_frame, validate_envelope
from .validation import ContextValidationError, QueryValidationError


class CdsTcpServer:
    def __init__(self, service, *, max_connections=16):
        self.service = service
        self.max_connections = max_connections
        self.active = 0
        self.ingestion = asyncio.Lock()
        self.tasks = set()
        self.server = None

    async def start(self, host="127.0.0.1", port=0):
        self.server = await asyncio.start_server(self.handle, host, port, limit=1_048_580)
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
        # Commit work is reconciled rather than abandoned on clean shutdown.
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)

    async def work(self, envelope):
        # Cancellation must not release admission/ingestion capacity while a DB
        # commit continues in a thread. A lost reply is reconciled by its receipt.
        worker = asyncio.create_task(asyncio.to_thread(self.service.dispatch, envelope))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            try:
                await worker
            except Exception:
                pass
            raise

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        envelope = {}
        admitted = self.active < self.max_connections
        if admitted:
            self.active += 1
        response = {"protocol_version": VERSION, "operation_id": None, "correlation_id": None}
        try:
            if not admitted:
                # No body allocation for rejected excess connections.
                return
            async with asyncio.timeout(30):
                envelope = await read_frame(reader)
                validate_envelope(envelope)
                response.update(operation_id=envelope["operation_id"], correlation_id=envelope.get("correlation_id"))
                if envelope["operation"] == "context":
                    async with self.ingestion:
                        result = await self.work(envelope)
                else:
                    result = await self.work(envelope)
                response.update(ok=True, retryable=False, **result)
        except CdsError as error:
            response.update(ok=False, status_code=error.status, retryable=error.status in {429, 503},
                            error={"code": error.code, "message": str(error)})
        except (ContextValidationError, QueryValidationError):
            response.update(ok=False, status_code=422, retryable=False,
                            error={"code": "validation_failed", "message": "Payload does not satisfy the application contract."})
        except (TransportError, asyncio.IncompleteReadError):
            response.update(ok=False, status_code=400, retryable=False,
                            error={"code": "invalid_envelope", "message": "Invalid or unsupported TCP message."})
        except TimeoutError:
            response.update(ok=False, status_code=503, retryable=True,
                            error={"code": "service_timeout", "message": "Service exchange timed out; retry the same operation."})
        except Exception:
            response.update(ok=False, status_code=503, retryable=True,
                            error={"code": "service_unavailable", "message": "Service is unavailable."})
        finally:
            try:
                if admitted:
                    try:
                        frame = encode(response)
                    except TransportError:
                        response = {**response, "ok": False, "status_code": 503, "retryable": True,
                                    "error": {"code": "response_too_large", "message": "Response exceeds service capacity."}}
                        response.pop("result", None)
                        frame = encode(response)
                    writer.write(frame)
                    await asyncio.wait_for(writer.drain(), 5)
            except (OSError, TimeoutError):
                pass
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 5)
            except (OSError, TimeoutError):
                pass
            if admitted:
                self.active -= 1
            self.tasks.discard(task)
