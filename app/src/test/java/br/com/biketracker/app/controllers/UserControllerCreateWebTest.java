package br.com.biketracker.app.controllers;

import br.com.biketracker.app.entities.User;
import br.com.biketracker.app.entities.enums.TipoSanguineo;
import br.com.biketracker.app.services.UserService;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.WebMvcTest;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

import java.time.LocalDateTime;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@WebMvcTest(controllers = UserController.class, properties = {
        "spring.autoconfigure.exclude=org.springframework.boot.autoconfigure.security.servlet.SecurityAutoConfiguration"
})
class UserControllerCreateWebTest {

    @Autowired
    private MockMvc mockMvc;

    @MockitoBean
    private UserService userService;

    @Test
    @DisplayName("POST /api/user - Deve aceitar tipoSanguineo pelo nome do enum (O_POSITIVO)")
    void createUser_AcceptsEnumName() throws Exception {
        User saved = new User("Victor", "victor@teste.com", "hash", 26, 74.5,
                LocalDateTime.of(1998, 3, 19, 0, 0), TipoSanguineo.O_POSITIVO);
        saved.setId("user-1");

        when(userService.save(any(User.class))).thenReturn(saved);

        String body = """
                {
                  "name": "Victor",
                  "email": "victor@teste.com",
                  "password": "Password123!",
                  "age": 26,
                  "weight": 74.5,
                  "bornAt": "1998-03-19T00:00:00",
                  "tipoSanguineo": "O_POSITIVO"
                }
                """;

        mockMvc.perform(post("/api/user")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isCreated())
                .andExpect(jsonPath("$.tipoSanguineo").value("O_POSITIVO"));
    }

    @Test
    @DisplayName("POST /api/user - Deve aceitar tipoSanguineo pela descrição (O+)")
    void createUser_AcceptsEnumDescription() throws Exception {
        User saved = new User("Victor", "victor@teste.com", "hash", 26, 74.5,
                LocalDateTime.of(1998, 3, 19, 0, 0), TipoSanguineo.O_POSITIVO);
        saved.setId("user-1");

        when(userService.save(any(User.class))).thenReturn(saved);

        String body = """
                {
                  "name": "Victor",
                  "email": "victor@teste.com",
                  "password": "Password123!",
                  "age": 26,
                  "weight": 74.5,
                  "bornAt": "1998-03-19T00:00:00",
                  "tipoSanguineo": "O+"
                }
                """;

        mockMvc.perform(post("/api/user")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isCreated())
                .andExpect(jsonPath("$.tipoSanguineo").value("O_POSITIVO"));
    }

    @Test
    @DisplayName("POST /api/user - Deve retornar 400 quando tipoSanguineo for inválido")
    void createUser_InvalidTipoSanguineoReturns400() throws Exception {
        String body = """
                {
                  "name": "Victor",
                  "email": "victor@teste.com",
                  "password": "Password123!",
                  "age": 26,
                  "weight": 74.5,
                  "bornAt": "1998-03-19T00:00:00",
                  "tipoSanguineo": "INVALIDO"
                }
                """;

        mockMvc.perform(post("/api/user")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.status").value(400));
    }
}
