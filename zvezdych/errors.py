class ApiError(Exception):
    """Ошибка с понятным текстом для владельца (неверная настройка, нет чата и т.п.)."""

    def __init__(self, code: str, message: str = "", status: int = 400):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status
