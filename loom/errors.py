class LoomError(Exception):
    def __init__(self, status, code, message, **details):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def invalid(message):
    return LoomError(400, 'invalid_input', message)


def missing(message):
    return LoomError(404, 'not_found', message)


def conflict(code, message, **details):
    return LoomError(409, code, message, **details)
