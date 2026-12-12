"""Conversions between Qt UTF-16 positions and Python string indexes.

Qt measures text positions in UTF-16 code units, while Python indexes strings
by code point. The two agree for most text but drift apart for characters
outside the Basic Multilingual Plane (emoji, some symbols), which take two
UTF-16 units. These helpers translate between the two so editor cursors and
Python slices always point at the same character.
"""


def utf16_length(text):
    """Return the number of QTextCursor position units in text.

    Parameters
    ----------
    text : str
        Text whose length Qt would measure.

    Returns
    -------
    int
        Length of ``text`` in UTF-16 code units.
    """
    # Each UTF-16 code unit is two bytes; surrogatepass keeps lone
    # surrogates encodable instead of raising.
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def python_index(text, qt_position):
    """Translate a UTF-16 cursor offset to a Python string index.

    Parameters
    ----------
    text : str
        Text the Qt position refers to.
    qt_position : int
        Cursor offset in UTF-16 code units.

    Returns
    -------
    int
        Index into ``text`` (in code points) of the same position.
    """
    # Cut the UTF-16 bytes at the Qt offset, then decode the prefix back
    # to Python characters: its length is the code-point index.
    prefix = text.encode("utf-16-le", errors="surrogatepass")[: qt_position * 2]
    return len(prefix.decode("utf-16-le", errors="surrogatepass"))
