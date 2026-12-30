"""Operation failures classified by the owner of the persisted result."""

from review_tasks.sgr_schema import ReviewYamlError


class ReviewResultCorrupted(ReviewYamlError):
    """The persisted result cannot be read or safely updated."""


class CandidateLineRangeError(ReviewYamlError):
    def __init__(
        self, file: str, start_line: int, end_line: int, min_line: int, max_line: int,
    ) -> None:
        super().__init__(
            f"Строки {start_line}-{end_line} файла `{file}` вне допустимого диапазона "
            f"{min_line}-{max_line}."
        )
        self.details = {
            "start_line": start_line,
            "end_line": end_line,
            "min_line": min_line,
            "max_line": max_line,
        }
