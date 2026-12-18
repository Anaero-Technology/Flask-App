// Hydrogen, ammonia and hydrogen sulphide are measured in ppm; every other
// gas is a percentage.
const PPM_GASES = ['H2', 'NH3', 'H2S'];

export const isPpmGas = (gas) => PPM_GASES.includes(gas);

export const gasUnit = (gas) => (isPpmGas(gas) ? 'ppm' : '%');

// Decimals worth showing: CO is only ever a small fraction of a percent, and
// the ammonia sensor only goes up to 50 ppm
const FIXED_DECIMALS = { CO: 3, NH3: 1, H2: 0, H2S: 0 };
const gasDecimals = (gas, percentDecimals) => FIXED_DECIMALS[gas] ?? percentDecimals;

export const formatGasNumber = (gas, value, percentDecimals = 2) => (
  Number.isFinite(value) ? value.toFixed(gasDecimals(gas, percentDecimals)) : 'N/A'
);

// '61.20%', '0.120%', '240 ppm'
export const formatGasValue = (gas, value, percentDecimals = 2) => (
  Number.isFinite(value)
    ? `${formatGasNumber(gas, value, percentDecimals)}${isPpmGas(gas) ? ' ppm' : '%'}`
    : 'N/A'
);
