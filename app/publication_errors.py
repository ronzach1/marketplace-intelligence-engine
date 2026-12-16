API_ERRORS = {"UNAUTHENTICATED", "PERMISSION_DENIED", "NOT_FOUND", "INVALID_ARGUMENT",
              "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION", "INTERNAL", "UNAVAILABLE"}


class PublicationError(ValueError):
    def __init__(self, operation, code, status=None):
        self.operation, self.code, self.status = operation, code, status
        super().__init__(f"Workbook {operation.replace('_', ' ')} failed ({code}"
                         + (f", HTTP {status})" if status is not None else ")"))

    def diagnostic(self):
        return {"operation": self.operation, "code": self.code, "http_status": self.status}

    @classmethod
    def response(cls, operation, response):
        try:
            code = response.json().get("error", {}).get("status")
        except (ValueError, AttributeError):
            code = None
        status = response.status_code
        fallback = {401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
                    429: "RESOURCE_EXHAUSTED"}.get(status, "HTTP_ERROR")
        return cls(operation, code if isinstance(code, str) and code in API_ERRORS else fallback, status)
