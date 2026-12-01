Require canonical unpadded base64url and reject excessively nested JSON when reading JWT headers for signing key selection.
Require joserfc 1.7.2 or newer so signature verification also rejects padded JWT headers.
