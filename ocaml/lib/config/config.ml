(** Configuration loader — stub.

    Phase 1: returns defaults.
    Phase 2: TOML file parsing. *)

let load _path = Schema.default
let default = Schema.default
