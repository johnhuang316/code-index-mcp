"""
Search Strategies for Code Indexer

This module defines the abstract base class for search strategies and will contain
concrete implementations for different search tools like ugrep, ripgrep, etc.
"""
import os
import re
import sys
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

from ..indexing.qualified_names import normalize_file_path
from ..path_containment import is_link_outside, is_path_within


class SearchResults:
    """Matches grouped by file, without files whose real target is outside base_path."""

    def __init__(self, base_path: str):
        self.matches: Dict[str, List[Tuple[int, str]]] = {}
        self._base_path = base_path
        self._directories_inside: Dict[str, bool] = {}
        self._files_outside: Dict[str, bool] = {}

    def is_outside(self, reported_path: str) -> bool:
        """Return True if a path reported by a search tool leads outside base_path."""
        if reported_path not in self._files_outside:
            full_path = os.path.join(self._base_path, reported_path)
            directory = os.path.dirname(full_path)
            if directory not in self._directories_inside:
                self._directories_inside[directory] = is_path_within(directory, self._base_path)
            self._files_outside[reported_path] = (
                not self._directories_inside[directory]
                or is_link_outside(full_path, self._base_path)
            )
        return self._files_outside[reported_path]

    def add(self, reported_path: str, line_number: int, content: str) -> None:
        """Add a line under its path relative to base_path, unless the file is outside."""
        if self.is_outside(reported_path):
            return
        relative_path = reported_path
        if os.path.isabs(relative_path):
            relative_path = os.path.relpath(relative_path, os.path.normpath(self._base_path))
        # Bytes of a name that are not valid text cannot be sent in a response
        relative_path = relative_path.encode("utf-8", "replace").decode("utf-8")
        self.matches.setdefault(normalize_file_path(relative_path), []).append(
            (line_number, content)
        )


def parse_search_output(
    output: str,
    base_path: str
) -> Dict[str, List[Tuple[int, str]]]:
    """
    Parse the text output of command-line search tools (ag, rg, ug).

    Args:
        output: The raw output from the command-line tool.
        base_path: The base path of the project to make file paths relative.

    Returns:
        A dictionary where keys are file paths and values are lists of (line_number, line_content) tuples.
        Files whose real target is outside base_path are left out.
    """
    results = SearchResults(base_path)

    for line in output.strip().split('\n'):
        if not line.strip():
            continue
        try:
            # Try to parse as a matched line first (format: path:linenum:content)
            parts = line.split(':', 2)
            
            # Check if this might be a context line (format: path-linenum-content)
            # Context lines use '-' as separator in grep/ag output
            if len(parts) < 3 and '-' in line:
                # Try to parse as context line
                # Match pattern: path-linenum-content or path-linenum-\tcontent
                match = re.match(r'^(.*?)-(\d+)[-\t](.*)$', line)
                if match:
                    file_path_abs = match.group(1)
                    line_number_str = match.group(2)
                    content = match.group(3)
                else:
                    # If regex doesn't match, skip this line
                    continue
            elif sys.platform == "win32" and len(parts) >= 3 and len(parts[0]) == 1 and parts[1].startswith('\\'):
                # Handle Windows paths with drive letter (e.g., C:\path\file.txt)
                file_path_abs = f"{parts[0]}:{parts[1]}"
                line_number_str = parts[2].split(':', 1)[0]
                content = parts[2].split(':', 1)[1] if ':' in parts[2] else parts[2]
            elif len(parts) >= 3:
                # Standard format: path:linenum:content
                file_path_abs = parts[0]
                line_number_str = parts[1]
                content = parts[2]
            else:
                # Line doesn't match any expected format
                continue
            
            results.add(file_path_abs, int(line_number_str), content)
        except (ValueError, IndexError):
            # Silently ignore lines that don't match the expected format
            # This can happen with summary lines or other tool-specific output
            pass

    return results.matches


def create_word_boundary_pattern(pattern: str) -> str:
    """
    Create word boundary patterns for partial matching.
    This is NOT true fuzzy search, but allows matching words at boundaries.
    
    Args:
        pattern: Original search pattern
        
    Returns:
        Word boundary pattern for regex matching
    """
    # Escape any regex special characters to make them literal
    escaped = re.escape(pattern)
    
    # Create word boundary pattern that matches:
    # 1. Word at start of word boundary (e.g., "test" in "testing")
    # 2. Word at end of word boundary (e.g., "test" in "mytest") 
    # 3. Whole word (e.g., "test" as standalone word)
    if len(pattern) >= 3:  # Only for patterns of reasonable length
        # This pattern allows partial matches at word boundaries
        boundary_pattern = f"\\b{escaped}|{escaped}\\b"
    else:
        # For short patterns, require full word boundaries to avoid too many matches
        boundary_pattern = f"\\b{escaped}\\b"
    
    return boundary_pattern
class SearchStrategy(ABC):
    """
    Abstract base class for a search strategy.
    
    Each strategy is responsible for searching code using a specific tool or method.
    """

    def build_exclude_args(self, exclude_patterns: List[str]) -> List[str]:
        """Translate user-configured exclude patterns into CLI arguments.

        Args:
            exclude_patterns: User-configured patterns to exclude (from additional_exclude_patterns)

        Returns:
            List of CLI arguments for this search tool
        """
        return []

    @property
    @abstractmethod
    def name(self) -> str:
        """The name of the search tool (e.g., 'ugrep', 'ripgrep')."""
        pass

    @abstractmethod
    def is_available(self) -> bool:
        """
        Check if the search tool for this strategy is available on the system.
        
        Returns:
            True if the tool is available, False otherwise.
        """
        pass

    @abstractmethod
    def search(
        self,
        pattern: str,
        base_path: str,
        case_sensitive: bool = True,
        context_lines: int = 0,
        file_pattern: Optional[str] = None,
        fuzzy: bool = False,
        regex: bool = False,
        exclude_patterns: Optional[List[str]] = None
    ) -> Dict[str, List[Tuple[int, str]]]:
        """
        Execute a search using the specific strategy.

        Args:
            pattern: The search pattern.
            base_path: The root directory to search in.
            case_sensitive: Whether the search is case-sensitive.
            context_lines: Number of context lines to show around each match.
            file_pattern: Glob pattern to filter files (e.g., "*.py").
            fuzzy: Whether to enable fuzzy/partial matching.
            regex: Whether to enable regex pattern matching.

        Returns:
            A dictionary mapping filenames to lists of (line_number, line_content) tuples.
        """
        pass
