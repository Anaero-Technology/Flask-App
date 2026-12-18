import React, { useState, useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { TestTube } from 'lucide-react';
import { useAuth } from './AuthContext';
import { formatGasName } from '../utils/gasNames';
import { EC_SENSOR_NUMBERS } from '../utils/ecSensors';

// Which electrochemical sensors this test reads while recirculating. The
// backend switches the third manifold to match when the test starts. Renders
// nothing if the firmware cannot select sensors or none are connected.
function EcSensorConfig({ device, showDeviceName, sequence, onChange }) {
    const { authFetch } = useAuth();
    const { t: tPages } = useTranslation('pages');
    const [state, setState] = useState(null);
    const [loadFailed, setLoadFailed] = useState(false);
    const sequenceRef = useRef(sequence);
    sequenceRef.current = sequence;

    const load = async () => {
        try {
            const response = await authFetch(`/api/v1/chimera/${device.id}/ec_sensors`);
            const data = await response.json();
            if (!response.ok || !data.success) throw new Error(data.error || data.message);

            setLoadFailed(false);
            setState(data);
            if (!data.supported || data.sensors.length === 0) {
                onChange(device.id, null);
                return;
            }
            // Keep an earlier choice, else start from the device's own setting,
            // dropping sensors that are no longer connected
            const connected = EC_SENSOR_NUMBERS.map(num => data.sensors.some(s => s.sensor_number === num));
            const keepConnected = (seq) => connected.map((isOn, idx) => (isOn && seq?.[idx] === '1' ? '1' : '0')).join('');
            if (sequenceRef.current === '0000') return;
            const choices = [sequenceRef.current, data.service_sequence, '1111'].map(keepConnected);
            onChange(device.id, choices.find(seq => seq.includes('1')));
        } catch (error) {
            console.error('Error fetching electrochemical sensors:', error);
            setLoadFailed(true);
        }
    };

    useEffect(() => {
        load();
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [device.id]);

    const toggleSensor = (sensorNumber, enabled) => {
        const digits = (sequence || '0000').split('');
        digits[EC_SENSOR_NUMBERS.indexOf(sensorNumber)] = enabled ? '1' : '0';
        onChange(device.id, digits.join(''));
    };

    if (loadFailed) {
        return (
            <div className="flex items-center gap-3 text-xs text-amber-600">
                <span>{tPages('chimera_config.ec_load_failed')}{showDeviceName && ` (${device.name})`}</span>
                <button type="button" onClick={load} className="font-medium underline">
                    {tPages('chimera_config.ec_retry')}
                </button>
            </div>
        );
    }
    if (!state?.supported || state.sensors.length === 0) return null;

    const noneSelected = !(sequence || '').includes('1');

    return (
        <div className="bg-gray-50 px-3 py-2 rounded-lg border border-gray-200 text-sm space-y-2">
            <div className="flex flex-wrap items-center gap-x-6 gap-y-2">
                <div className="flex items-center gap-2 text-gray-600 font-medium">
                    <TestTube size={14} />
                    <span>{tPages('chimera_config.ec_sensors')}{showDeviceName && ` (${device.name})`}</span>
                </div>
                {state.sensors.map(sensor => (
                    <label key={sensor.sensor_number} className="flex items-center gap-2 cursor-pointer select-none text-xs text-gray-700">
                        <input
                            type="checkbox"
                            checked={sequence?.[EC_SENSOR_NUMBERS.indexOf(sensor.sensor_number)] === '1'}
                            onChange={(e) => toggleSensor(sensor.sensor_number, e.target.checked)}
                            className="w-3.5 h-3.5 text-blue-600 border-gray-300 rounded focus:ring-blue-500"
                        />
                        <span className="font-bold">{formatGasName(sensor.gas_name)}</span>
                        <span className="text-gray-400">#{sensor.sensor_number}</span>
                    </label>
                ))}
            </div>
            <p className={`text-xs ${noneSelected ? 'text-amber-600' : 'text-gray-500'}`}>
                {tPages(noneSelected ? 'chimera_config.ec_none_selected' : 'chimera_config.ec_help')}
            </p>
        </div>
    );
}

export default EcSensorConfig;
