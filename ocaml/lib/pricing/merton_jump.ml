(** Merton jump-diffusion model for option pricing with tail risk.

    Extends Black-Scholes by adding Poisson jumps:
      dS/S = (r - λk)dt + σ dW + J dN

    where N is a Poisson process with intensity λ, and J is the
    jump size (log-normal with mean μ_J and vol σ_J).

    The price is an infinite series of BS prices weighted by Poisson
    probabilities, truncated at N terms:

      C_JD = Σ_{n=0}^{N} (e^{-λ'T} (λ'T)^n / n!) × BS(S, K, T, r_n, σ_n)

    where:
      λ' = λ(1 + k), k = exp(μ_J + σ_J²/2) - 1
      r_n = r - λk + n·ln(1+k)/T
      σ_n² = σ² + n·σ_J²/T

    This correctly prices the fat tails that BS ignores,
    making OTM puts more expensive (realistic crash pricing).

    Reference: Merton (1976), "Option pricing when underlying stock
    returns are discontinuous" *)

open! Core

type params =
  { spot : float
  ; strike : float
  ; tte : float
  ; vol : float           (** Diffusion volatility *)
  ; rate : float
  ; jump_intensity : float  (** λ: expected jumps per year, default 1.0 *)
  ; jump_mean : float       (** μ_J: mean log-jump size, default -0.10 = -10% crash *)
  ; jump_vol : float        (** σ_J: jump size vol, default 0.20 *)
  ; option_type : Sibyl_contract.Instrument.option_type
  ; n_terms : int          (** Series truncation, default 20 *)
  }

(** Default jump parameters (use with actual spot/strike/etc). *)
let default_jump_intensity = 1.0
let default_jump_mean = -0.10     (* average crash: -10% *)
let default_jump_vol = 0.20       (* crash size uncertainty: ±20% *)
let default_n_terms = 20

(** Price an option under the Merton jump-diffusion model. *)
let price (p : params) : (float, string) result =
  if Float.(p.spot <= 0.0 || p.strike <= 0.0 || p.tte <= 0.0 || p.vol <= 0.0) then
    Error "Invalid params"
  else if Float.(p.jump_intensity < 0.0) then
    Error "Invalid jump_intensity (must be >= 0)"
  else if Float.(p.jump_intensity = 0.0) then
    (* No jumps → degenerate to pure Black-Scholes. Avoids log(0) NaN
       from the Poisson weight formula when lambda_prime = 0. *)
    let bs_params = Black_scholes.{
      spot = p.spot; strike = p.strike; tte = p.tte;
      vol = p.vol; rate = p.rate; option_type = p.option_type;
    } in
    (match Black_scholes.price bs_params with
     | Ok px -> Ok px
     | Error _ -> Error "BS pricing failed for zero-jump case")
  else begin
    let lambda = p.jump_intensity in
    let mu_j = p.jump_mean in
    let sigma_j = p.jump_vol in

    (* k = E[J] - 1 = exp(mu_J + sigma_J^2/2) - 1 *)
    let k = Float.exp (mu_j +. 0.5 *. sigma_j *. sigma_j) -. 1.0 in
    let lambda_prime = lambda *. (1.0 +. k) in

    let total_price = ref 0.0 in
    let log_fact = ref 0.0 in  (* log(n!) *)

    for n = 0 to p.n_terms - 1 do
      if n > 0 then log_fact := !log_fact +. Float.log (Float.of_int n);

      (* Adjusted rate and vol for this term *)
      let n_f = Float.of_int n in
      let r_n = p.rate -. lambda *. k +. n_f *. Float.log (1.0 +. k) /. p.tte in
      let sigma_n_sq = p.vol *. p.vol +. n_f *. sigma_j *. sigma_j /. p.tte in
      let sigma_n = Float.sqrt (Float.max 0.001 sigma_n_sq) in

      (* Poisson weight: e^{-λ'T} (λ'T)^n / n!
         For n=0: weight = e^{-λ'T} directly (avoids 0 * log(…) = NaN). *)
      let log_weight =
        if n = 0 then (-. lambda_prime *. p.tte)
        else (-. lambda_prime *. p.tte)
             +. n_f *. Float.log (lambda_prime *. p.tte)
             -. !log_fact
      in
      let weight = Float.exp log_weight in

      (* BS price with adjusted params *)
      let bs_params = Black_scholes.{
        spot = p.spot; strike = p.strike; tte = p.tte;
        vol = sigma_n; rate = r_n; option_type = p.option_type;
      } in
      (match Black_scholes.price bs_params with
       | Ok bs_price -> total_price := !total_price +. weight *. bs_price
       | Error _ -> ())
    done;

    Ok !total_price
  end

(** Compute the jump-diffusion IV (the BS-equivalent vol that matches the JD price).
    This shows how much "extra vol" the jumps add — useful for comparing
    JD fair value vs market IV. *)
let implied_vol_premium (p : params) : float =
  match price p with
  | Error _ -> 0.0
  | Ok jd_price ->
    (* Binary search for BS vol that matches JD price *)
    let low = ref 0.01 in
    let high = ref 3.0 in
    for _ = 0 to 50 do
      let mid = (!low +. !high) /. 2.0 in
      let bs = Black_scholes.{ spot = p.spot; strike = p.strike; tte = p.tte;
                                vol = mid; rate = p.rate; option_type = p.option_type } in
      match Black_scholes.price bs with
      | Ok bs_price ->
        if Float.(bs_price < jd_price) then low := mid
        else high := mid
      | Error _ -> ()
    done;
    let jd_iv = (!low +. !high) /. 2.0 in
    jd_iv -. p.vol  (* premium = JD implied vol - diffusion vol *)
