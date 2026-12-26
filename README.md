

# ChromaVertex Swarm: Experiments in Robot Cooperation

<p align="center">
  <img src="./docs/images/diagrams/chromavertex_collage.webp" alt="The ChromaVertex swarm idea" width="85%">
</p>

ChromaVertex is a community hobby project focused on cooperative robot networks. 

As members of the *Deep Dive Guild* at [Melbourne TechGuilds](https://techguilds.au/), we are building inexpensive VertexBots to explore swarm behaviour, computer vision, geometry, and distributed algorithms. Our aim is to create a shared platform where each person can assemble one or more robots, take them home, and continue developing algorithms between group sessions, not to compete with sophisticated research platforms, but to learn, experiment, and enjoy the journey together.

The project is intentionally low-cost (roughly $120 per robot in early
estimates), and it supports different levels of involvement. You can
explore as deeply as you like, from 3D printing and hardware assembly to
image processing, sensor fusion, and distributed control algorithms.

This is not only about building a single robot. It is about building a
common experimental ecosystem that enables both independent progress and
collaborative swarm experiments.

## Design Concept: VertexBot

Each VertexBot is designed to observe its surroundings and detect other
VertexBots.

When a robot detects another, it shares relative pose information with the
group. With these exchanged observations, robots can apply trilateration
and/or triangulation methods to estimate their own positions.

On top of localization, the robots can run formation-control behaviors
to create coordinated group motion patterns.

For the project's background, inspirations and roadmap, see the [Deep Dive project page](https://sekerci.info/~ahmet/networked_robotics/deep_dive.html).

## Repositories and Hardware List

We use [KiCad](https://www.kicad.org/) for the circuit
designs. Since we selected ESP32s3-CAMs as the "eyes" of VertexBots, the main software
development is ESP-IDF toolchain.

### VertexBots

#### Major Components
- The [VertexBot parts table](docs/system/vbot_parts.md) summarizes our 
current thinking on its major components.

#### Software
- We keep the main firmware on this repository.
- See [experiments](./experiments/README.md) for how to get started.


#### Hardware 
- VertexBot circuit designs (main board, camera
A and B boards, and the secondary board): [https://github.com/patrickdiligent/VertexBot](https://github.com/patrickdiligent/VertexBot)

#### Mechanical designs
A copy of the original TinkerCAD design can be accessed [here](https://www.tinkercad.com/things/cBpLkmOKBvk-collaborative-vertexbot?sharecode=FqrdYfkQOXZAbtHebHe8xVfQGdgGjd8ijDDE0WWGgSE). TinkerCAD exported .stl files are stored in the following repositories:
- PS arm: [https://github.com/mhavill/Chromavertex-PS_Arm](https://github.com/mhavill/Chromavertex-PS_Arm)
- Fuseboard: https://github.com/mhavill/ChromaVertex-Fuseboard
- Tower connector: https://github.com/mhavill/Chromavertex-TowerConnector
- Body: [https://github.com/mhavill/ChromaVertex_3D_Prints](https://github.com/mhavill/ChromaVertex_3D_Prints) 

### Arena Beacons
- Firmware for the arena beacons: [https://github.com/mhavill/beacon1-v4](https://github.com/mhavill/beacon1-v4)

### Experiments
- ChromaVertex light pole detection: [https://github.com/uozuAho/chroma_pole_detect](https://github.com/uozuAho/chroma_pole_detect)
