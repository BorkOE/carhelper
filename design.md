This software is a sort of car-pool helper, but for only one car. It helps the users (plan for two, but could theoretically be used by more owners or guests that use the car occationally). 
The backend and frontend is served on a raspberry pi 4 with limited reseources, so it should be lightweight if possible. 

The web interface has 
- A login page. Title: "Vart fan är bilen?!" Subtitle: "En app för att hitta biljäveln och undvika parkeringsböter". Warning on bottom "Obs, använd på egen risk. Vi kan inte garantera att tjänsten alltid fungerar som förväntat"
  - There is no signup. Only admin (me) create users and invites
  - user-name and password
- an interactive map (with some free basemap)
  - shows where the car was last logged as parked
- a button to log car parking location
  - uses the phone location (android and iphone). It is important that it is somewhat accurate (~10m), so maybe let it run for a short while, or use the mean of a few measurements. 
- A car-parking status that is activated when the user logs the car as parked somewhere.
  - It overlays the car location (point) with geodata about car parking rules (Sweden, Malmö) for that location. For example:
    - Is it date-parking? Use current datetime to calculate when the car needs to be moved etc. 
    - Specifically, it is "Boendeparkering" in Malmö that needs to be tracked. On different dates and times, the cars cannot be parked in certain locations. 
  - The car-parking status shows the latest legal time that the car can be parked there. 
- Feedback functionality: should be easy to leave a message to the developer (me) about feature requests, reporting problems etc.  

Other functionality
- The core function of the app is to keep track of the car position so other people can find it. 
- Another feature is to warn the users if the car is parked in an illigal way that will result in municipal fines (according to swedish rules)
  - This should not be on the level of "did I park to close to a pedestrian crossing?", this is the responsibility of the driver. Instead, the app should help out with tricky rules about what dates parking is allowed in a specific location, as this is different for different streets around the neighborhood
  - The main parking type to track is "Boendeparkering" as it works in Malmö, Sweden (see link below for more information). The generak 24h parking rule in sweden etc. is out of the scope for this app to track.  
  - The warning is sent out well in time (say 18:00 the day before) before the car needs to be moved. First one chill warning, then one critical warning 4 hours before it needs to be moved.
- More features maybe come later (users can add geometries for parking rules if we can't grab that geodata from official sources).


Unresolved questions (research):
- How do we get information on parking rules?
  - As this app will be relevant in 99% of the time (for my intended users) only in one smaller location around where they live, I could add this geodata (what parking rules apply where) manually if we can't get access to it via api or download. 
- Notifications should be sent at least by email but preferably also whatsapp. Research if it is possible to send messages to the users via whatsapp from this software (without phone, sim card etc. ). Using my (the developer) account with some api would be acceptable also.


"Boendeparkering" that my intended users has: "GKZ"  
https://malmo.se/Bo-och-leva/Stadsmiljo-och-trafik/Parkering/Boendeparkering.html

Some Malmö geodata is open. Look for example at:  
https://opendata.malmo.se/@malmo/parkeringsavgifter
- This is parking fees though, not quite what we need...