import fnmatch
import glob
import logging
import os
import re
import warnings
from collections.abc import Generator
from typing import Any, Literal, cast

import numpy as np
import pandas as pd
import parse

from filefisher._utils import (
    _find_keys,
    emit_user_level_warning,
    natural_keys,
    product_dict,
    update_dict_with_kwargs,
)

logger = logging.getLogger(__name__)

_FILE_FINDER_REPR = """<FileFinder{maybe_test_paths}>
path_pattern: '{path_pattern}'
file_pattern: '{file_pattern}'

keys: {repr_keys}
"""

RAISE_WARN_IGNORE = Literal["raise", "warn", "ignore"]
RAISE_WARN_ALLOW = Literal["raise", "warn", "allow"]


_RESERVED_PLACEHOLDERS = {"keys", "on_parse_error", "on_empty", "on_missing"}


def _assert_valid_keys(keys) -> None:

    for key in _RESERVED_PLACEHOLDERS:
        if key in keys:
            raise ValueError(f"'{key}' is not a valid placeholder")


def _assert_unique(df: pd.DataFrame) -> None:

    duplicates = df.duplicated(keep=False)

    if duplicates.any():
        duplicated = df[duplicates].head()
        msg = f"Non-unique metadata detected.\nFirst five duplicates:\n{duplicated}"

        raise ValueError(msg)


class _FinderBase:
    def __init__(self, pattern: str, suffix: str = "") -> None:

        self.pattern = pattern
        self.keys = _find_keys(pattern)
        _assert_valid_keys(self.keys)
        self.parser = parse.compile(self.pattern)

        if self.parser.fixed_fields:
            msg = (
                "Only named fields are currently allowed: avoid empty braces and"
                " leading underscores."
            )
            raise ValueError(msg)

        self._suffix = suffix

        # replace the fmt spec - add the capture group again
        self._pattern_no_fmt_spec = re.sub(
            r"\{([A-Za-z0-9_]+)(:.*?)\}", r"{\1}", pattern
        )

    def create_name(self, keys=None, **keys_kwargs) -> str:
        """build name from keys

        Parameters
        ----------
        keys : dict
            Dictionary containing keys to create the name.
        **keys_kwargs : {key: indexer, ...}, optional
            The keyword arguments form of ``keys``. When the same key is passed in
            ``keys`` and ``keys_kwargs`` the latter takes priority.
        """

        keys = update_dict_with_kwargs(keys, **keys_kwargs)

        return self._pattern_no_fmt_spec.format(**keys)


class _Finder(_FinderBase):

    def find(
        self,
        keys=None,
        *,
        on_parse_error: RAISE_WARN_IGNORE = "raise",
        on_empty: RAISE_WARN_ALLOW = "raise",
        on_missing: RAISE_WARN_IGNORE = "warn",
        **keys_kwargs,
    ) -> "FileContainer":
        """find files in the file system using the file and path (folder) pattern

        Parameters
        ----------
        keys : dict
            Dictionary containing keys to create the search pattern. Several names can
            be passed for each key as list (interpreted as or). None is ignored.
        on_parse_error : "raise" | "warn" | "ignore", default: "raise"
            What to do if a path/file name cannot be parsed. If "raise" raises a ValueError,
            if "warn" raises a warning and if "ignore" ignores the file.
        on_empty : "raise" | "warn" | "allow", default: "raise"
            Behaviour when no files are found: "raise" (default) raises a ValueError,
            "warn" raises a warning. For "warn" and "allow" an empty FileContainer is returned.
        on_missing : "raise" | "warn" | "ignore", default: "warn"
            Behaviour when no files are found for a subset of search keys, e.g., when
            searching for `foo=["a", "b"]` and only `"a"` is found. "warn" (default)
             raises a warning, "raise" raises a ValueError.
        **keys_kwargs : {key: indexer, ...}, optional
            The keyword arguments form of ``keys``. When the same key is passed in
            ``keys`` and ``keys_kwargs`` the latter takes priority.

        Notes
        -----
        Missing ``keys`` are replaced with ``"*"``.

        """

        keys = update_dict_with_kwargs(keys, **keys_kwargs)

        # ignore None values
        keys = {key: value for key, value in keys.items() if value is not None}

        if superfluous := keys.keys() - set(self.keys):
            superfluous = ", ".join(sorted(superfluous))
            msg = f"superfluous keys passed: {superfluous}"
            emit_user_level_warning(msg)

        if on_parse_error not in ("raise", "warn", "ignore"):
            raise ValueError(
                f"Unknown value for 'on_parse_error': '{on_parse_error}'. Must be one of 'raise', 'warn' or 'ignore'."
            )

        if on_empty not in ("raise", "warn", "allow"):
            raise ValueError(
                f"Unknown value for 'on_empty': '{on_empty}'. Must be one of 'raise', 'warn' or 'allow'."
            )

        # wrap strings and scalars in list
        for key, value in keys.items():
            if isinstance(value, str) or np.ndim(value) == 0:
                keys[key] = [value]

        all_paths: list[str] = list()
        all_patterns: list[str] = list()
        pattern_not_found: list[str] = list()
        for one_search_dict in product_dict(**keys):

            # add wildcard for all undefined keys
            cond_dict = dict.fromkeys(self.keys, "*") | one_search_dict
            full_pattern = self.create_name(**cond_dict)

            # avoid searching one pattern twice
            if full_pattern in all_patterns:
                continue

            paths = sorted(self._glob(full_pattern), key=natural_keys)

            if len(paths) == 0:
                pattern_not_found.append(full_pattern)

            all_paths += paths

            all_patterns.append(full_pattern)

        if len(all_paths) == 0:
            msg = "Found no files matching criteria. Tried the following pattern(s):"
            msg += "".join(f"\n- '{pattern}'" for pattern in all_patterns)
            msg += "\nConfigure this {kind} with `on_empty`."

            if on_empty == "raise":
                raise ValueError(msg.format(kind="error"))
            elif on_empty == "warn":
                emit_user_level_warning(msg.format(kind="warning"))
        elif pattern_not_found:
            msg = "Explicitly searched keys/ key combinations not found for the following pattern(s):"
            msg += "".join(f"\n- '{pattern}'" for pattern in pattern_not_found)
            msg += "\nConfigure this {kind} with `on_missing`."

            if on_missing == "raise":
                raise ValueError(msg.format(kind="error"))
            elif on_missing == "warn":
                emit_user_level_warning(msg.format(kind="warning"))

        # NOTE: also creates the correct (empty) df if no paths are found
        df = self._parse_paths(all_paths, on_parse_error=on_parse_error)
        _assert_unique(df)

        return FileContainer(df)

    def find_single(self, keys=None, **keys_kwargs) -> "FileContainer":
        """
        find exactly one file/ path in the file system using the file and path pattern

        Parameters
        ----------
        keys : dict
            Dictionary containing keys to create the search pattern.
        **keys_kwargs : {key: indexer, ...}, optional
            The keyword arguments form of ``keys``. When the same key is passed in
            ``keys`` and ``keys_kwargs`` the latter takes priority.

        Notes
        -----
        Missing ``keys`` are replaced with ``"*"``.

        Raises
        ------
        ValueError : if more or less than one file/ path is found
        """

        fc = self.find(keys, on_parse_error="raise", on_empty="raise", **keys_kwargs)

        if len(fc) > 1:
            n_found = len(fc)
            msg = (
                f"Found more than one ({n_found}) files/ paths. Please adjust your"
                f" query.\nFirst five files/ paths:\n{fc.df.head()}"
            )
            raise ValueError(msg)

        return fc

    @staticmethod
    def _glob(pattern: str) -> list[str]:
        """Return a list of paths matching a pathname pattern

        Notes
        -----
        glob has it's own method so it can be mocked by the tests

        """

        return glob.glob(pattern)

    def _parse_paths(self, paths, on_parse_error: RAISE_WARN_IGNORE) -> pd.DataFrame:

        valid_paths: list[str] = list()
        out = list()
        for path in paths:
            parsed = self.parser.parse(path)

            if parsed is None:
                if on_parse_error == "raise":
                    raise ValueError(
                        f"Could not parse '{path}' with the pattern '{self.pattern}' - are"
                        " there contradictory values? Configure this error with `on_parse_error`."
                    )
                elif on_parse_error == "warn":
                    emit_user_level_warning(
                        f"Could not parse '{path}' with the pattern '{self.pattern}' - are"
                        " there contradictory values? Configure this warning with `on_parse_error`."
                    )
                elif on_parse_error == "ignore":
                    pass
            else:
                valid_paths.append(path)
                parsed = cast(parse.Result, parsed)
                out.append(list(parsed.named.values()))

        index = pd.Index(valid_paths, name="path") + self._suffix
        df = pd.DataFrame(out, columns=self.keys, index=index)
        return df


class FileFinder:

    def __init__(
        self, path_pattern: str | os.PathLike, file_pattern: str, *, test_paths=None
    ) -> None:
        """find and create file names based on python format syntax

        Parameters
        ----------
        path_pattern : str
            String denoting the path (folder) pattern where everything variable is
            enclosed in curly braces.
        file_pattern : str
            String denoting the file pattern where everything variable is enclosed in
            curly braces.
        test_paths : list of str, default None
            A list of paths to use instead of querying the file system. To be used for
            testing and demonstration.

        Examples
        --------
        >>> path_pattern = "/root/{category}"
        >>> file_pattern = "{category}_file_{number}"

        >>> ff = FileFinder(path_pattern, file_pattern)
        """

        if os.path.sep in file_pattern:
            raise ValueError(
                f"`file_pattern` cannot contain path separator ('{os.path.sep}')"
            )

        # cannot search for files (only paths and full)
        self.file = _FinderBase(file_pattern)
        # ensure path_pattern ends with a /
        self.path = _Finder(os.path.join(path_pattern, ""), suffix="*")
        self.full = _Finder(os.path.join(path_pattern, file_pattern))

        self.keys_path = self.path.keys
        self.keys_file = self.file.keys
        self.keys = self.full.keys

        self.file_pattern = self.file.pattern
        self.path_pattern = self.path.pattern
        self._full_pattern = self.full.pattern

        if test_paths is not None:

            if isinstance(test_paths, str):
                test_paths = [test_paths]

            if len(test_paths) != len(set(test_paths)):
                raise ValueError("`test_paths` are not unique")

            self._set_test_paths(test_paths)
        else:
            self._test_paths = None

    def _set_test_paths(self, test_paths):

        self._test_paths = test_paths

        # use fnmatch.filter to 'glob' pseudo-filenames
        def finder(pattern: str) -> list[str]:

            # make fnmatch work (almost) the same as glob
            if pattern.endswith(os.path.sep):
                # remove duplicate paths (i.e. if the filename made it non-unique)
                paths_ = sorted(
                    set(os.path.dirname(s) + os.path.sep for s in test_paths)
                )
            else:
                paths_ = test_paths

            return fnmatch.filter(paths_, pattern)

        # overwrite the glob implementation
        self.path._glob = finder
        self.full._glob = finder

    def create_path_name(self, keys=None, **keys_kwargs) -> str:
        """build path (folder) name from keys

        Parameters
        ----------
        keys : dict
            Dictionary containing keys to create the path (folder) name.
        **keys_kwargs : {key: indexer, ...}, optional
            The keyword arguments form of ``keys``. When the same key is passed in
            ``keys`` and ``keys_kwargs`` the latter takes priority.

        Examples
        --------
        >>> path_pattern = "/root/{category}"
        >>> file_pattern = "{category}_file_{number}"

        >>> ff = FileFinder(path_pattern, file_pattern)
        >>> ff.create_path_name(category="foo")
        '/root/foo/'

        >>> ff.create_path_name(dict(category="foo"))
        '/root/foo/'

        >>> ff.create_path_name(dict(category="foo"), category="bar")
        '/root/bar/'
        """

        # warnings.warn("'create_path_name' is deprecated, use 'path.create_name' instead")
        return self.path.create_name(keys, **keys_kwargs)

    def create_file_name(self, keys=None, **keys_kwargs) -> str:
        """build file name from keys

        Parameters
        ----------
        keys : dict
            Dictionary containing keys to create the file name.
        **keys_kwargs : {key: indexer, ...}, optional
            The keyword arguments form of ``keys``. When the same key is passed in
            ``keys`` and ``keys_kwargs`` the latter takes priority.

        Examples
        --------
        >>> path_pattern = "/root/{category}"
        >>> file_pattern = "{category}_file_{number}"

        >>> ff = FileFinder(path_pattern, file_pattern)
        >>> ff.create_file_name(category="foo", number=1)
        'foo_file_1'

        >>> ff.create_file_name(dict(category="foo", number=1))
        'foo_file_1'

        >>> ff.create_file_name(dict(category="foo", number=1), category="bar")
        'bar_file_1'
        """

        # warnings.warn("'create_file_name' is deprecated, use 'file.create_name' instead")
        return self.file.create_name(keys, **keys_kwargs)

    def create_full_name(self, keys=None, **keys_kwargs) -> str:
        """build full (folder + file) name from keys

        Parameters
        ----------
        keys : dict
            Dictionary containing keys to create the full (folder + file) name.
        **keys_kwargs : {key: indexer, ...}, optional
            The keyword arguments form of ``keys``. When the same key is passed in
            ``keys`` and ``keys_kwargs`` the latter takes priority.

        Examples
        --------
        >>> path_pattern = "/root/{category}"
        >>> file_pattern = "{category}_file_{number}"

        >>> ff = FileFinder(path_pattern, file_pattern)
        >>> ff.create_full_name(category="foo", number=1)
        '/root/foo/foo_file_1'

        >>> ff.create_full_name(dict(category="foo", number=1))
        '/root/foo/foo_file_1'

        >>> ff.create_full_name(dict(category="foo", number=1), category="bar")
        '/root/bar/bar_file_1'
        """

        # warnings.warn("'create_full_name' is deprecated, use 'full.create_name' instead")
        return self.full.create_name(keys, **keys_kwargs)

    def find_paths(
        self,
        keys=None,
        *,
        on_parse_error: RAISE_WARN_IGNORE = "raise",
        on_empty: RAISE_WARN_ALLOW = "raise",
        on_missing: RAISE_WARN_IGNORE = "warn",
        **keys_kwargs,
    ) -> "FileContainer":
        """find files in the file system using the file and path (folder) pattern

        Parameters
        ----------
        keys : dict
            Dictionary containing keys to create the search pattern. Several names can
            be passed for each key as list (interpreted as or). None is ignored.
        on_parse_error : "raise" | "warn" | "skip", default: "raise"
            What to do if a path/file name cannot be parsed. If "raise" raises a ValueError,
            if "warn" raises a warning and if "skip" ignores the file.
        on_empty : "raise" | "warn" | "allow", default: "raise"
            Behaviour when no files are found: "raise" (default) raises a ValueError,
            "warn" raises a warning. For "warn" and "allow" an empty FileContainer is returned.
        on_missing : "raise" | "warn" | "ignore", default: "warn"
            Behaviour when no files are found for a subset of search keys, e.g., when
            searching for `foo=["a", "b"]` and only `"a"` is found. "warn" (default)
             raises a warning, "raise" raises a ValueError.
        **keys_kwargs : {key: indexer, ...}, optional
            The keyword arguments form of ``keys``. When the same key is passed in
            ``keys`` and ``keys_kwargs`` the latter takes priority.

        Notes
        -----
        Missing ``keys`` are replaced with ``"*"``.

        Examples
        --------
        >>> path_pattern = "/root/{category}"
        >>> file_pattern = "{category}_file_{number}"
        >>> test_paths = [
        ...     "/root/foo/foo_file_1",
        ...     "/root/foo/foo_file_2",
        ...     "/root/bar/bar_file_1",
        ...     "/root/baz/baz_file_1",
        ... ]
        >>> ff = FileFinder(path_pattern, file_pattern, test_paths=test_paths)

        >>> ff.find_paths()
        <FileContainer: 3 paths>
                    category
        path
        /root/bar/*      bar
        /root/baz/*      baz
        /root/foo/*      foo
        >>> ff.find_paths(category="foo")
        <FileContainer: 1 paths>
                    category
        path
        /root/foo/*      foo

        >>> ff.find_paths({"category": ["foo", "bar"]})
        <FileContainer: 2 paths>
                    category
        path
        /root/foo/*      foo
        /root/bar/*      bar
        """
        return self.path.find(
            keys,
            on_parse_error=on_parse_error,
            on_empty=on_empty,
            on_missing=on_missing,
            **keys_kwargs,
        )

    def find_files(
        self,
        keys=None,
        *,
        on_parse_error: RAISE_WARN_IGNORE = "raise",
        on_empty: RAISE_WARN_ALLOW = "raise",
        on_missing: RAISE_WARN_IGNORE = "warn",
        **keys_kwargs,
    ) -> "FileContainer":
        """find files in the file system using the file pattern

        Parameters
        ----------
        keys : dict
            Dictionary containing keys to create the search pattern. Several names can
            be passed for each key as list (interpreted as or). None is ignored.
        on_parse_error : "raise" | "warn" | "skip", default: "raise"
            What to do if a path/file name cannot be parsed. If "raise" raises a ValueError,
            if "warn" raises a warning and if "skip" ignores the file.
        on_empty : "raise" | "warn" | "allow", default: "raise"
            Behaviour when no files are found: "raise" (default) raises a ValueError,
            "warn" raises a warning. For "warn" and "allow" an empty FileContainer is returned.
        on_missing : "raise" | "warn" | "ignore", default: "warn"
            Behaviour when no files are found for a subset of search keys, e.g., when
            searching for `foo=["a", "b"]` and only `"a"` is found. "warn" (default)
             raises a warning, "raise" raises a ValueError.
        **keys_kwargs : {key: indexer, ...}, optional
            The keyword arguments form of ``keys``. When the same key is passed in
            ``keys`` and ``keys_kwargs`` the latter takes priority.

        Notes
        -----
        Missing ``keys`` are replaced with ``"*"``.

        Examples
        --------
        >>> path_pattern = "/root/{category}"
        >>> file_pattern = "{category}_file_{number}"
        >>> test_paths = [
        ...     "/root/foo/foo_file_1",
        ...     "/root/foo/foo_file_2",
        ...     "/root/foo/foo_file_3",
        ...     "/root/bar/bar_file_1",
        ...     "/root/baz/baz_file_1",
        ... ]
        >>> ff = FileFinder(path_pattern, file_pattern, test_paths=test_paths)

        >>> ff.find_files()  # searches "/root/*/*_file_*"
        <FileContainer: 5 paths>
                            category number
        path
        /root/bar/bar_file_1      bar      1
        /root/baz/baz_file_1      baz      1
        /root/foo/foo_file_1      foo      1
        /root/foo/foo_file_2      foo      2
        /root/foo/foo_file_3      foo      3

        >>> ff.find_files(number=[1, 2]) # searches /root/*/*_file_1 and /root/*/*_file_2
        <FileContainer: 4 paths>
                            category number
        path
        /root/bar/bar_file_1      bar      1
        /root/baz/baz_file_1      baz      1
        /root/foo/foo_file_1      foo      1
        /root/foo/foo_file_2      foo      2

        >>> meta = {"category": "foo", "number": [1, 2]}
        >>> ff.find_files(meta, category="foo") # searcges /root/foo/foo_file_1 /root/foo/foo_file_2
        <FileContainer: 2 paths>
                            category number
        path
        /root/foo/foo_file_1      foo      1
        /root/foo/foo_file_2      foo      2
        """
        return self.full.find(
            keys,
            on_parse_error=on_parse_error,
            on_empty=on_empty,
            on_missing=on_missing,
            **keys_kwargs,
        )

    def find_single_path(self, keys=None, **keys_kwargs) -> "FileContainer":
        """
        find exactly one path in the file system using the path pattern

        Parameters
        ----------
        keys : dict
            Dictionary containing keys to create the search pattern.
        **keys_kwargs : {key: indexer, ...}, optional
            The keyword arguments form of ``keys``. When the same key is passed in
            ``keys`` and ``keys_kwargs`` the latter takes priority.

        Notes
        -----
        Missing ``keys`` are replaced with ``"*"``.

        Raises
        ------
        ValueError
            if more or less than one path is found.
        """

        return self.path.find_single(keys, **keys_kwargs)

    def find_single_file(self, keys=None, **keys_kwargs) -> "FileContainer":
        """
        find exactly one file in the file system using the file and path pattern

        Parameters
        ----------
        keys : dict
            Dictionary containing keys to create the search pattern.
        **keys_kwargs : {key: indexer, ...}, optional
            The keyword arguments form of ``keys``. When the same key is passed in
            ``keys`` and ``keys_kwargs`` the latter takes priority.

        Notes
        -----
        Missing ``keys`` are replaced with ``"*"``.

        Raises
        ------
        ValueError
            if more or less than one file is found.
        """

        return self.full.find_single(keys, **keys_kwargs)

    def __repr__(self) -> str:

        repr_keys = "', '".join(sorted(self.full.keys))
        repr_keys = f"'{repr_keys}'"

        tp = self._test_paths
        maybe_test_paths = "" if tp is None else f" ({len(tp)} test_paths)"

        msg = _FILE_FINDER_REPR.format(
            maybe_test_paths=maybe_test_paths,
            path_pattern=self.path.pattern,
            file_pattern=self.file.pattern,
            repr_keys=repr_keys,
        )

        return msg


class FileContainer:

    def __init__(self, df: pd.DataFrame) -> None:
        """FileContainer gathers paths and their metadata

        Parameters
        ----------
        df : pd.DataFrame
            DataFrame with info about found paths from FileFinder.
        """

        self.df = df

    def __iter__(self):

        warnings.warn(
            "iterating over a `FileContainer` is deprecated. Use ``.paths``, ``.meta``"
            " or ``.items() instead.",
            FutureWarning,
            stacklevel=2,
        )

        for index, element in self.df.iterrows():
            yield index, element.to_dict()

    def __getitem__(self, key):

        if isinstance(key, int | np.integer):
            # use iloc -> there can be more than one element with index 0
            element = self.df.iloc[key]

            return element.name, element.to_dict()
        # assume slice or [1]
        else:
            df = self.df.iloc[key]
            return type(self)(df)

    @property
    def meta(self) -> list[dict[str, Any]]:
        """Return metadata as list of dictionaries"""
        records = self.df.to_dict("records")
        records = cast(list[dict[str, Any]], records)
        return records

    @property
    def paths(self) -> list[str]:
        """Return paths as list"""
        return self.df.index.to_list()

    def items(self) -> Generator[tuple[str, dict[str, Any]], None, None]:
        """Return a generator of (path, metadata) tuples"""
        for index, element in self.df.iterrows():
            index = cast(str, index)
            yield index, element.to_dict()

    def search(self, **query) -> "FileContainer":
        """subset paths given a search query

        Parameters
        ----------
        **query : Mapping[str, str | int | list[str | int]]
            Search query.

        Returns
        -------
        search_result : FileContainer

        Notes
        -----
        - individual conditions are combined with "and", e.g., ``model="a", exp="b"``
          requires the model to be "a" and the experiment to be "b".
        - conditions for a key are combined with "or", e.g., ``model=["a", "b"]``
          matches for both.
        - passing ``None`` as condition ignores it, e.g., ``model=None``.
        """

        df = self._get_subset(**query)
        return type(self)(df)

    def search_single(self, **query) -> "FileContainer":
        """find exactly one path given a search query - raises an error otherwise

        Parameters
        ----------
        **query : Mapping[str, str | int | list[str | int]]
            Search query.

        Returns
        -------
        search_result : FileContainer

        See Also
        --------
        FileContainer.search
        """

        fc = self.search(**query)

        if len(fc) == 0:
            msg = "Found no paths"
            raise ValueError(msg)

        if len(fc) > 1:
            n_found = len(fc)
            msg = (
                f"Found more than one ({n_found}) paths. Please adjust your"
                f" query.\nFirst five paths:\n{fc.df.head()}"
            )
            raise ValueError(msg)

        return fc

    def search_intersection(self, search_key, intersect_key) -> "FileContainer":
        """subset paths that have the same value for `intersect_key` along `search_key`

        Parameters
        ----------
        search_key : str
            Key along wich to search for intersecting values of `intersect_key`.

        intersect_key : str
            Key whose values are intersected between the values found for each value of `search_key`.

        Returns
        -------
        search_result : FileContainer

        Examples
        --------
        >>> fc = FileContainer(pd.DataFrame({
        ... "path": ["./folder1/file_1.txt", "./folder1/file_2.txt", "./folder2/file_1.txt"],
        ... "folder": ["folder1", "folder1", "folder2"],
        ... "file": ["file_1.txt", "file_2.txt", "file_1.txt"],
        ... }).set_index("path"))
        >>> fc.search_intersection(search_key = "folder", intersect_key = "file") # returns FileContainer with paths that have the same value for `files` along `folders`.
        <FileContainer: 2 paths>
                               folder        file
        path
        ./folder1/file_1.txt  folder1  file_1.txt
        ./folder2/file_1.txt  folder2  file_1.txt

        Raises
        ------
        ValueError
            If no intersecting values of `intersect_key` are found along `search_key`.
            Or if `search_key` or `intersect_key` are not in the DataFrame.

        """

        intersect_key_values = {}
        for key in self.df[search_key].values:
            intersect_key_values[key] = set(
                self.search(**{search_key: key}).df[intersect_key].values
            )

        intersection = set.intersection(*intersect_key_values.values())

        if intersection == set():
            msg = f"No intersecting values of '{intersect_key}' found along '{search_key}'."
            raise ValueError(msg)

        df = self._get_subset(**{intersect_key: list(intersection)})
        return type(self)(df)

    def concat(self, other, drop_duplicates=True) -> "FileContainer":
        """concatenate two FileContainers

        Parameters
        ----------
        other : FileContainer
            The other FileContainer to concatenate.
        drop_duplicates : bool, default True
            Drop duplicates after concatenating.

        Returns
        -------
        FileContainer
            The concatenated FileContainer.

        Raises
        ------
        ValueError
            If the other object is not a FileContainer.
        ValueError
            If the two FileContainers do not have the same keys (in the same order).
        """

        if not isinstance(other, FileContainer):
            raise ValueError("Can only concatenate two FileContainers.")

        if not self.df.columns.equals(other.df.columns):
            raise ValueError("FileContainers must have the same keys.")

        df = pd.concat([self.df, other.df])

        if drop_duplicates:
            df = df.drop_duplicates()

        return type(self)(df)

    def _get_subset(self, **query) -> pd.DataFrame:
        if not query:
            return pd.DataFrame(
                [], columns=self.df.columns, index=pd.Index([], name="path")
            )

        # ignore None values
        query = {key: value for key, value in query.items() if value is not None}

        sel = np.ones_like(self.df.index, dtype=bool)
        for key, value in query.items():
            # isin does not handle scalars
            value = [value] if np.ndim(value) == 0 else value

            sel &= self.df[key].isin(value)

        return self.df[sel]

    def __len__(self) -> int:
        return self.df.__len__()

    def __repr__(self) -> str:

        n_paths = len(self)

        msg = f"<FileContainer: {n_paths} paths>\n"
        return msg + self.df.__repr__()

    def _repr_html_(self) -> str:

        n_paths = len(self)

        msg = f"<pre>&lt;FileContainer: {n_paths} paths&gt;</pre>"
        return msg + self.df._repr_html_()  # type: ignore[operator]
