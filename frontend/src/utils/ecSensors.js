// Electrochemical sensors sit in sensor slots 5-8, in the same order as the
// four digits of an EC service sequence ('1010' = sensors 5 and 7 in service).
export const EC_SENSOR_NUMBERS = [5, 6, 7, 8];

export const formatEcService = (sequence) => (
    EC_SENSOR_NUMBERS.filter((_, idx) => sequence?.[idx] === '1').join(', ')
);
