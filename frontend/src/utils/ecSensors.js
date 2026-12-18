// Electrochemical sensors sit in sensor slots 5-8, in the same order as the
// four digits of an EC service sequence ('1010' = sensors 5 and 7 in service).
export const EC_SENSOR_NUMBERS = [5, 6, 7, 8];

// '1010' -> '#5, #7', or noneLabel for '0000'
export const formatEcService = (sequence, noneLabel) => (
    EC_SENSOR_NUMBERS.filter((_, idx) => sequence?.[idx] === '1').map(num => `#${num}`).join(', ') || noneLabel
);
