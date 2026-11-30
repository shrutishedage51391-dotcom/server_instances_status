package com.example.serverstatus;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.stereotype.Controller;
import org.springframework.stereotype.Service;
import org.springframework.ui.Model;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.ResponseBody;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.beans.factory.annotation.Autowired;

import jakarta.persistence.Entity;
import jakarta.persistence.GeneratedValue;
import jakarta.persistence.GenerationType;
import jakarta.persistence.Id;

import java.util.List;

@SpringBootApplication
public class ServerStatusTrackerApplication {
    public static void main(String[] args) {
        SpringApplication.run(ServerStatusTrackerApplication.class, args);
    }
}

// --- Model ---
@Entity
class Server {
    @Id
    @GeneratedValue(strategy = GenerationType.IDENTITY)
    private Long id;
    private String name;
    private String status;

    
    public Long getId() {
        return id;
    }

    public void setId(Long id) {
        this.id = id;
    }

    public String getName() {
        return name;
    }

    public void setName(String name) {
        this.name = name;
    }

    public String getStatus() {
        return status;
    }

    public void setStatus(String status) {
        this.status = status;
    }
}

// --- Repository ---
interface ServerRepository extends JpaRepository<Server, Long> {
}

// --- Service ---
@Service
class ServerService {
    @Autowired
    private ServerRepository serverRepository;

    public List<Server> getAllServers() {
        return serverRepository.findAll();
    }

    public Server updateServerStatus(Long id, String status) {
        Server server = serverRepository.findById(id).orElseThrow(() -> new RuntimeException("Server not found"));
        server.setStatus(status);
        return serverRepository.save(server);
    }
}

// --- Controller ---
@Controller
class ServerController {
    @Autowired
    private ServerService serverService;

    @GetMapping("/")
    public String viewServers(Model model) {
        List<Server> servers = serverService.getAllServers();
        model.addAttribute("servers", servers);
        return "servers";
    }

    @GetMapping("/api/servers")
    @ResponseBody
    public List<Server> getServerStatuses() {
        return serverService.getAllServers();
    }

    @PostMapping("/update-status")
    public String updateStatus(@RequestParam Long id, @RequestParam String status) {
        serverService.updateServerStatus(id, status);
        return "redirect:/";
    }
}
