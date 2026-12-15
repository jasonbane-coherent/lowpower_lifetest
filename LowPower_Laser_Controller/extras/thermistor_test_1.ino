/*
	Thermistor Test Demo: 100k NTC 3950
	-------------------------------------
	This sketch demonstrates how to read a 100k NTC 3950 thermistor using a voltage divider and convert the reading to Celsius.

	--- WIRING INSTRUCTIONS ---
	[Voltage Divider Circuit]
	(5V) ---[leg 1] [100kΩ Resistor] [leg 2]---+---[leg 1] [Thermistor] [leg 2]---(GND)
																						 |
																					 (A0)

	- Connect leg 1 of the 100kΩ resistor to 5V.
	- Connect leg 2 of the resistor to leg 1 of the thermistor and to Arduino analog pin A0.
	- Connect leg 2 of the thermistor to GND.
	- The analog pin (A0) taps the junction between the resistor and thermistor.

	[Notes on Arbitrary Choices]
	- Analog Pin (A0):
			* A0 is used here for convenience, but any analog-capable pin (A0–A5 on most Arduinos) will work. Just update THERMISTOR_PIN accordingly.
			* Choose a pin that is free and convenient for your wiring.
	- 100kΩ Resistor:
			* The fixed resistor value should match the nominal resistance of your thermistor (100kΩ at 25°C) for best accuracy around room temperature.
			* You can use a different value, but you must update SERIES_RESISTOR in the code and expect the most accurate readings near the temperature where the two resistances are equal.
	- 5V Supply:
			* 5V is used here, but you can use 3.3V if your Arduino operates at that voltage. Update VCC in the code if needed.
			* The actual supply voltage should match what your board provides to the analog reference.
	- Analog Reference:
			* By default, the analog reference is VCC. For more accuracy, you can use an external reference and call analogReference(EXTERNAL), but then VCC in the code should match your reference voltage.

	[Summary]
	- A0: Reads the voltage at the divider midpoint (resistor leg 2 / thermistor leg 1 junction).

	- 100kΩ resistor: Leg 1 to 5V, leg 2 to A0/thermistor.
			* Why 100kΩ? The fixed resistor is chosen to match the nominal resistance of the thermistor (100kΩ at 25°C). This maximizes the sensitivity and accuracy of the voltage divider around room temperature, where the thermistor and resistor are equal. If you use a much higher or lower value, the voltage at A0 will be compressed toward one end of the ADC range for most temperatures, reducing measurement resolution and accuracy in the region you care about most.
			* If you use a different value (e.g., 10kΩ), update SERIES_RESISTOR in the code, but expect the best accuracy near the temperature where the thermistor's resistance equals the fixed resistor.
	- Thermistor: Leg 1 to A0/resistor, leg 2 to GND.

	This forms a classic voltage divider, allowing you to calculate the thermistor's resistance from the analog reading.

	[Signal Flow: From Voltage Divider to Displayed Temperature]
	-------------------------------------------------------------------
	1. The voltage divider (resistor + thermistor) creates a voltage at the junction (A0) that depends on the thermistor's resistance, which changes with temperature.
	2. This analog voltage (between 0V and VCC) is fed into the Arduino's analog pin A0.
	3. The Arduino's ADC (Analog-to-Digital Converter) samples this voltage and converts it to a digital value (0–1023 for a 10-bit ADC).
	4. The sketch reads this digital value (adcValue) using analogRead().
	5. Using the known value of the fixed resistor and the ADC reading, the code calculates the thermistor's resistance using the voltage divider formula:
			 Rt = Rs * (ADC_MAX / adcValue - 1)
		 where Rt = thermistor resistance, Rs = series resistor, ADC_MAX = 1023.
	6. The resistance is then converted to temperature using the Beta (Steinhart-Hart simplified) equation, which relates resistance to temperature for NTC thermistors.
	7. The resulting temperature (in Celsius) is printed to the serial monitor, along with the raw ADC value and calculated resistance.

	In summary: The analog voltage at A0 encodes the thermistor's resistance (and thus temperature). The Arduino digitizes this voltage, the code extracts the resistance, and then mathematically converts it to a temperature for display.
*/

#define THERMISTOR_PIN   A0      // Analog pin for thermistor (can be A0–A5; see notes above)
#define SERIES_RESISTOR  100000  // 100k Ohm series resistor (should match thermistor nominal value)
#define NOMINAL_RESISTOR 100000  // 100k Ohm at 25°C (thermistor nominal value)
#define NOMINAL_TEMP     25      // 25°C reference temperature (arbitrary, matches datasheet)
#define B_COEFFICIENT    3950    // Beta coefficient for 3950 thermistor (from datasheet)
#define ADC_MAX          1023.0  // 10-bit ADC maximum value (for standard Arduino)
#define VCC              5.0     // Supply voltage (set to 3.3 if using 3.3V board)

// ---------------------------------------------------------------------------
// Arduino setup: Initialize serial output
// ---------------------------------------------------------------------------
void setup() {
	Serial.begin(115200);
	Serial.println(F("Thermistor Test Demo (100k NTC 3950)"));
	Serial.println(F("ADC,Resistance (Ohm),Temp (C)"));
}

// ---------------------------------------------------------------------------
// Main loop: Read thermistor, calculate resistance and temperature, print results
// ---------------------------------------------------------------------------
void loop() {
	// 1. Read the analog value from the voltage divider
	int adcValue = analogRead(THERMISTOR_PIN);

	// 2. Calculate the thermistor resistance from the ADC value
	//    Vout = VCC * (Rt / (Rt + Rs))
	//    Rt = Rs * (ADC_MAX / adcValue - 1)
	float resistance = SERIES_RESISTOR * ((ADC_MAX / (float)adcValue) - 1.0);

	// 3. Convert resistance to temperature using the Beta (Steinhart-Hart simplified) equation
	//    T = 1 / (1/To + (1/B) * ln(R/Ro)) - 273.15
	float steinhart;
	steinhart = resistance / NOMINAL_RESISTOR;          // (R/Ro)
	steinhart = log(steinhart);                         // ln(R/Ro)
	steinhart /= B_COEFFICIENT;                         // 1/B * ln(R/Ro)
	steinhart += 1.0 / (NOMINAL_TEMP + 273.15);         // + (1/To) [To in Kelvin]
	steinhart = 1.0 / steinhart;                        // Invert to get Kelvin
	steinhart -= 273.15;                                // Convert Kelvin to Celsius

	// 4. Print the results to the serial monitor
	Serial.print(adcValue);         // Raw ADC reading (0-1023)
	Serial.print(",");
	Serial.print(resistance, 1);    // Calculated resistance in Ohms
	Serial.print(",");
	Serial.println(steinhart, 2);   // Calculated temperature in Celsius

	// 5. Wait 1 second before next reading
	delay(1000);
}
