class ManagementError(Exception):
    def __init__(self, status, code, message, fields=None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.fields = fields or []

    def detail(self):
        return {'code':self.code,'message':self.message,'fields':self.fields}
