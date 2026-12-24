from quickquip.common.sanitize import sanitize_error_message


class GenerationProviderError(Exception):
    """Provider-facing error raised by multimodal generation backends."""

    def __init__(self, message: str = ""):
        super().__init__(sanitize_error_message(str(message)))

